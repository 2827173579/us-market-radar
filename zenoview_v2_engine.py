# -*- coding: utf-8 -*-
"""
ZenoView v2 纯白盒日线引擎（唯一算法主源：zenoview_v2_engine.py）

严格遵守：
1. 100% 纯白盒本地指标计算，无黑盒模型、100% 原创 Zeno 体系命名、无隐私信息；
2. 日线铁律：所有 BUY/TRIM/SELL 信号、Pocket Pivot、健康三线与逐日体检仅在 `1d` 日线计算与输出；
   `1w` 周线及 `1m` / `5m` / `15m` / `65m` / `4h` 分时图严禁生成或输出交易信号与逐日体检数组；
3. 反向做空 ETF (`inverse_etf`) 单独标记，不混入行业 RRG 与多头强势排行；
4. 所有数值经 `_clean_float` 清洗，确保 JSON 零 NaN / Infinity。
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


BROAD_1X_ETFS = frozenset({
    "SPY", "QQQ", "QQQM", "IWM", "DIA", "TLT", "GLD", "VOO", "VTI",
    "AGG", "BND", "IEF", "SHY", "LQD", "HYG", "SLV", "USO", "UNG",
    "RSP", "MDY", "VTV", "VUG", "SCHD", "EFA", "EEM", "VWO", "VEA", "UUP",
})

LEVERAGED_3X_ETFS = frozenset({
    "SOXL", "SOXS", "TQQQ", "SQQQ", "UPRO", "SPXU", "SPXL", "TNA", "TZA",
    "LABU", "LABD", "FNGU", "FNGD", "TECL", "TECS", "TMF", "TMV", "NUGT",
    "DUST", "YINN", "YANG", "UDOW", "SDOW", "FAS", "FAZ", "BULZ", "BERZ",
    "NAIL", "DFEN", "DRN", "DRV", "DPST", "GUSH", "DRIP", "BOIL", "KOLD",
    "UVXY", "SVXY", "CONL", "NVDL", "NVDS", "TSLL", "TSLS", "MSTU", "MSTX", "AMDL",
})


def get_hunt_buffer_pct(symbol: str) -> float:
    """按资产波动分档返回 S1 猎杀区缓冲比例 (%)。"""
    sym = str(symbol or "").strip().upper()
    if sym in BROAD_1X_ETFS:
        return 0.35
    if sym in LEVERAGED_3X_ETFS:
        return 0.85
    return 0.55


def _sr_tier_params(symbol: str) -> Dict[str, float]:
    """按资产波动分档返回撑压天梯聚类与 SL 止损约束参数。"""
    sym = str(symbol or "").strip().upper()
    if sym in BROAD_1X_ETFS:
        return {
            "buffer_pct": 0.35,
            "min_r2_gap_pct": 0.020,
            "r2_atr_cap": 4.5,
            "r2_r1_cap_mult": 1.07,
            "sl_min_pct": 0.012,
            "sl_max_pct": 0.025,
        }
    if sym in LEVERAGED_3X_ETFS:
        return {
            "buffer_pct": 0.85,
            "min_r2_gap_pct": 0.045,
            "r2_atr_cap": 6.5,
            "r2_r1_cap_mult": 1.22,
            "sl_min_pct": 0.028,
            "sl_max_pct": 0.060,
        }
    return {
        "buffer_pct": 0.55,
        "min_r2_gap_pct": 0.030,
        "r2_atr_cap": 5.5,
        "r2_r1_cap_mult": 1.14,
        "sl_min_pct": 0.018,
        "sl_max_pct": 0.040,
    }


def _cluster_sr_candidates(
    items: List[Tuple[float, int, float]],
    anchor_close: float,
    tol: float,
    ascending: bool,
) -> List[Tuple[float, int, float]]:
    """对同侧撑压候选做基于簇首锚点的近点聚类（|p - seed| <= tol 合并，彻底避免链式串联）。"""
    if not items:
        return []
    ordered = sorted(items, key=lambda x: x[0], reverse=not ascending)
    clusters: List[List[Tuple[float, int, float]]] = []
    for item in ordered:
        if not clusters or abs(item[0] - clusters[-1][0][0]) > tol:
            clusters.append([item])
        else:
            clusters[-1].append(item)
    reps: List[Tuple[float, int, float]] = []
    for grp in clusters:
        best = min(grp, key=lambda x: (x[1], -x[2], abs(x[0] - anchor_close)))
        reps.append(best)
    return reps


def _sr_tf_params(symbol: str, tf: str = "1d") -> Dict[str, Any]:
    """按资产波动分档与 K 线周期返回撑压天梯聚类与 SL 止损约束参数。"""
    base = _sr_tier_params(symbol)
    tf_norm = str(tf or "1d").strip().lower() or "1d"
    if tf_norm in ("1d", "1w"):
        return {
            **base,
            "tf": tf_norm,
            "tol_min_pct": 0.010,
            "tol_max_pct": 0.020,
            "near_floor_pct": 0.008,
            "fallback_r1_pct": 0.020,
            "sl_hunt_pad": 0.003,
            "round_pad_pct": 0.010,
        }
    if tf_norm == "1m":
        return {
            **base,
            "tf": tf_norm,
            "tol_min_pct": 0.0012,
            "tol_max_pct": 0.0045,
            "near_floor_pct": 0.0010,
            "fallback_r1_pct": 0.0035,
            "min_r2_gap_pct": 0.0035,
            "r2_atr_cap": 6.5,
            "r2_r1_cap_mult": 1.025,
            "buffer_pct": round(max(0.08, base["buffer_pct"] * 0.22), 2),
            "sl_min_pct": 0.0020,
            "sl_max_pct": 0.0080,
            "sl_hunt_pad": 0.0008,
            "round_pad_pct": 0.0015,
        }
    if tf_norm == "5m":
        return {
            **base,
            "tf": tf_norm,
            "tol_min_pct": 0.0020,
            "tol_max_pct": 0.0070,
            "near_floor_pct": 0.0018,
            "fallback_r1_pct": 0.0060,
            "min_r2_gap_pct": 0.0060,
            "r2_atr_cap": 6.0,
            "r2_r1_cap_mult": 1.045,
            "buffer_pct": round(max(0.12, base["buffer_pct"] * 0.35), 2),
            "sl_min_pct": 0.0035,
            "sl_max_pct": 0.0150,
            "sl_hunt_pad": 0.0012,
            "round_pad_pct": 0.0025,
        }
    if tf_norm in ("15m", "30m"):
        return {
            **base,
            "tf": tf_norm,
            "tol_min_pct": 0.0035,
            "tol_max_pct": 0.0100,
            "near_floor_pct": 0.0030,
            "fallback_r1_pct": 0.0090,
            "min_r2_gap_pct": 0.0100,
            "r2_atr_cap": 5.5,
            "r2_r1_cap_mult": 1.065,
            "buffer_pct": round(max(0.18, base["buffer_pct"] * 0.50), 2),
            "sl_min_pct": 0.0055,
            "sl_max_pct": 0.0220,
            "sl_hunt_pad": 0.0015,
            "round_pad_pct": 0.0040,
        }
    return {
        **base,
        "tf": tf_norm,
        "tol_min_pct": 0.0060,
        "tol_max_pct": 0.0150,
        "near_floor_pct": 0.0050,
        "fallback_r1_pct": 0.0140,
        "min_r2_gap_pct": max(0.014, base["min_r2_gap_pct"] * 0.65),
        "r2_r1_cap_mult": 1.0 + (base["r2_r1_cap_mult"] - 1.0) * 0.70,
        "buffer_pct": round(max(0.25, base["buffer_pct"] * 0.70), 2),
        "sl_min_pct": base["sl_min_pct"] * 0.65,
        "sl_max_pct": base["sl_max_pct"] * 0.70,
        "sl_hunt_pad": 0.0020,
        "round_pad_pct": 0.0060,
    }


def compute_sr_ladder(raw_df: pd.DataFrame, symbol: str = "", tf: str = "1d") -> Optional[Dict[str, Any]]:
    """
    纯白盒撑压天梯计算模块（聚类分层版）：综合 20/60/120 根波段高低点、局部拐点、
    60 根成交密集区 (Volume Profile POC / HVN) 与 EMA 均线，并按周期 (1m/5m/15m/65m/4h/1d/1w) 缩放间距，
    同侧近点聚类避免压力/支撑挤成一团，R1/R2 强弱分层拉开间距，SL 实用锚定 S1 猎杀区下沿下方。
    """
    df = _normalize_ohlcv_df(raw_df)
    if len(df) < 5:
        return None

    close_s = df["close"]
    high_s = df["high"]
    low_s = df["low"]
    open_s = df["open"]

    close = float(close_s.iloc[-1])
    if not math.isfinite(close) or close <= 0:
        return None

    digits = 3 if close < 10 else 2
    step = round(10.0 ** (-digits), digits)
    params = _sr_tf_params(symbol, tf=tf)
    tf_norm = str(params["tf"])
    buffer_pct = float(params["buffer_pct"])

    prev_close_s = close_s.shift(1).fillna(open_s)
    tr_s = pd.concat(
        [
            (high_s - low_s).abs(),
            (high_s - prev_close_s).abs(),
            (low_s - prev_close_s).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14_raw = float(tr_s.tail(14).mean()) if len(tr_s) > 0 else 0.0
    atr14 = atr14_raw if (math.isfinite(atr14_raw) and atr14_raw > 0) else max(close * 0.025, 0.05)

    cluster_tol = min(max(0.65 * atr14, close * params["tol_min_pct"]), close * params["tol_max_pct"])
    cluster_tol = max(cluster_tol, step * 2.0)
    near_floor = max(0.35 * atr14, close * params["near_floor_pct"], step * 2.0)

    # 1. 近 60 日 Volume Profile (POC & Top-3 HVN)
    tail60 = df.tail(min(60, len(df)))
    vp_low = float(tail60["low"].min())
    vp_high = float(tail60["high"].max())
    poc_raw = close
    hvn_levels: List[float] = []
    if math.isfinite(vp_low) and math.isfinite(vp_high) and vp_high > vp_low:
        n_bins = 24
        bin_w = (vp_high - vp_low) / float(n_bins)
        bins_vol = [0.0] * n_bins
        tp_vals = ((tail60["high"] + tail60["low"] + tail60["close"]) / 3.0).to_numpy(dtype=float)
        v_vals = tail60["volume"].to_numpy(dtype=float)
        for tp, vv in zip(tp_vals, v_vals):
            if not (math.isfinite(tp) and math.isfinite(vv) and vv > 0):
                continue
            b_idx = int((tp - vp_low) / bin_w)
            b_idx = max(0, min(n_bins - 1, b_idx))
            bins_vol[b_idx] += vv
        ranked_bins = sorted(range(n_bins), key=lambda idx: bins_vol[idx], reverse=True)
        if bins_vol[ranked_bins[0]] > 0:
            poc_raw = vp_low + (ranked_bins[0] + 0.5) * bin_w
            for b_idx in ranked_bins[:3]:
                if bins_vol[b_idx] > 0:
                    hvn_levels.append(vp_low + (b_idx + 0.5) * bin_w)

    # 2. 分层候选关键位池：(price, tier, weight)
    # tier=1 一级强阻/强撑：EMA200 / EMA50 / 20D~120D 波段高低 / 局部拐点
    # tier=2 常规阻/撑：EMA20 / POC&HVN / EMA10 / 5D~15D 短线高低
    weighted_cands: List[Tuple[float, int, float]] = []
    weighted_cands.append((float(close_s.ewm(span=200, adjust=False).mean().iloc[-1]), 1, 100.0))
    weighted_cands.append((float(close_s.ewm(span=50, adjust=False).mean().iloc[-1]), 1, 95.0))
    weighted_cands.append((float(close_s.ewm(span=20, adjust=False).mean().iloc[-1]), 2, 65.0))
    weighted_cands.append((float(close_s.ewm(span=10, adjust=False).mean().iloc[-1]), 2, 60.0))

    for win, w_tier, wt in ((120, 1, 88.0), (60, 1, 88.0), (20, 1, 82.0), (15, 2, 55.0), (10, 2, 55.0), (5, 2, 54.0)):
        sub = df.tail(min(win, len(df)))
        if len(sub) > 0:
            weighted_cands.append((float(sub["high"].max()), w_tier, wt))
            weighted_cands.append((float(sub["low"].min()), w_tier, wt))

    if len(tail60) >= 7:
        hi_arr = tail60["high"].to_numpy(dtype=float)
        lo_arr = tail60["low"].to_numpy(dtype=float)
        for i in range(3, len(tail60) - 3):
            if hi_arr[i] >= float(np.max(hi_arr[i - 3 : i + 4])):
                weighted_cands.append((float(hi_arr[i]), 1, 80.0))
            if lo_arr[i] <= float(np.min(lo_arr[i - 3 : i + 4])):
                weighted_cands.append((float(lo_arr[i]), 1, 80.0))

    weighted_cands.append((poc_raw, 2, 63.0))
    for hv in hvn_levels:
        weighted_cands.append((hv, 2, 61.0))

    valid_cands = [(float(p), t, w) for p, t, w in weighted_cands if math.isfinite(p) and p > 0]

    # 3. 阻力侧聚类与 R1 / R2 强弱分层
    res_raw = [c for c in valid_cands if c[0] >= close + near_floor]
    res_clusters = _cluster_sr_candidates(res_raw, close, cluster_tol, ascending=True)
    if res_clusters:
        r1_val = res_clusters[0][0]
    else:
        r1_val = close + max(atr14 * 1.15, close * params["fallback_r1_pct"])

    r2_min_tier1 = r1_val + max(1.0 * atr14, r1_val * params["min_r2_gap_pct"])
    r2_min_tier2 = r1_val + max(1.5 * atr14, r1_val * params["min_r2_gap_pct"])
    r2_cap = max(
        r2_min_tier2 + step * 2.0,
        min(close + params["r2_atr_cap"] * atr14, r1_val * params["r2_r1_cap_mult"]),
    )
    tier1_r2 = [c for c in (res_clusters[1:] + res_raw) if c[1] == 1 and r2_min_tier1 <= c[0] <= r2_cap]
    tier2_r2 = [c for c in (res_clusters[1:] + res_raw) if r2_min_tier2 <= c[0] <= r2_cap]
    if tier1_r2:
        # 优先命中最近且高权重的一级强阻（EMA50 / EMA200 / 波段前高）
        r2_val = sorted(tier1_r2, key=lambda c: (c[0], -c[2]))[0][0]
    elif tier2_r2:
        r2_val = sorted(tier2_r2, key=lambda c: (c[0], -c[2]))[0][0]
    else:
        r2_val = min(r2_cap, max(r2_min_tier2, r1_val + max(1.8 * atr14, r1_val * params["min_r2_gap_pct"])))

    # 4. 支撑侧聚类与 S1 / S2 分层
    sup_raw = [c for c in valid_cands if 0 < c[0] <= close - near_floor]
    sup_clusters = _cluster_sr_candidates(sup_raw, close, cluster_tol, ascending=False)
    if sup_clusters:
        s1_val = sup_clusters[0][0]
    else:
        s1_val = max(close * 0.5, close - max(atr14 * 1.15, close * params["fallback_r1_pct"]))

    s2_max_tier1 = s1_val - max(1.0 * atr14, s1_val * params["min_r2_gap_pct"])
    s2_max_tier2 = s1_val - max(1.5 * atr14, s1_val * params["min_r2_gap_pct"])
    s2_floor = max(step, close - params["r2_atr_cap"] * atr14)
    tier1_s2 = [c for c in (sup_clusters[1:] + sup_raw) if c[1] == 1 and s2_floor <= c[0] <= s2_max_tier1]
    tier2_s2 = [c for c in (sup_clusters[1:] + sup_raw) if s2_floor <= c[0] <= s2_max_tier2]
    if tier1_s2:
        s2_val = sorted(tier1_s2, key=lambda c: (-c[0], -c[2]))[0][0]
    elif tier2_s2:
        s2_val = sorted(tier2_s2, key=lambda c: (-c[0], -c[2]))[0][0]
    else:
        s2_val = max(step, s2_max_tier2)

    anchor_close = round(close, digits)
    r1 = round(r1_val, digits)
    r2 = round(r2_val, digits)
    s1 = round(s1_val, digits)
    s2 = round(s2_val, digits)

    # 5. 四舍五入后强保证 R2 > R1 > anchor_close > S1 > S2 > 0
    if r1 <= anchor_close:
        r1 = round(anchor_close + max(step * 2.0, anchor_close * params["round_pad_pct"]), digits)
    if r2 <= r1:
        r2 = round(r1 + max(step * 2.0, r1 * params["min_r2_gap_pct"]), digits)
    if s1 >= anchor_close:
        s1 = round(max(step * 4.0, anchor_close - max(step * 2.0, anchor_close * params["round_pad_pct"])), digits)
    if s2 >= s1:
        s2 = round(max(step * 2.0, s1 - max(step * 2.0, s1 * params["min_r2_gap_pct"])), digits)

    # 6. 实战 SL 防守严格锚定在 S1 猎杀区下沿下方并受分档上下限约束
    hunt_low = round(max(step, s1 * (1.0 - buffer_pct / 100.0)), digits)
    if hunt_low >= s1:
        hunt_low = round(max(step, s1 - step), digits)

    sl_dist = min(max(0.9 * atr14, s1 * params["sl_min_pct"]), s1 * params["sl_max_pct"])
    sl = round(max(step, s1 - sl_dist), digits)
    if sl >= hunt_low:
        sl = round(max(step, hunt_low - max(step, s1 * params["sl_hunt_pad"])), digits)

    # 7. 镜像计算做空猎杀区（R1 上沿缓冲带）与空头止损位 short_sl
    short_hunt_high = round(r1 * (1.0 + buffer_pct / 100.0), digits)
    if short_hunt_high <= r1:
        short_hunt_high = round(r1 + step, digits)

    short_sl_dist = min(max(0.9 * atr14, r1 * params["sl_min_pct"]), r1 * params["sl_max_pct"])
    short_sl = round(r1 + short_sl_dist, digits)
    if short_sl <= short_hunt_high:
        short_sl = round(short_hunt_high + max(step, r1 * params["sl_hunt_pad"]), digits)

    return {
        "tf": tf_norm,
        "r2": _clean_float(r2, digits),
        "r1": _clean_float(r1, digits),
        "s1": _clean_float(s1, digits),
        "s2": _clean_float(s2, digits),
        "sl": _clean_float(sl, digits),
        "short_sl": _clean_float(short_sl, digits),
        "poc": _clean_float(round(poc_raw, digits), digits),
        "hunt_zone": [_clean_float(hunt_low, digits), _clean_float(s1, digits)],
        "short_hunt_zone": [_clean_float(r1, digits), _clean_float(short_hunt_high, digits)],
        "buffer_pct": _clean_float(buffer_pct, 2),
        "anchor_close": _clean_float(anchor_close, digits),
    }


def compute_sr_confluence(
    intraday_sr: Optional[Dict[str, Any]],
    daily_sr: Optional[Dict[str, Any]],
    current_price: Optional[float] = None,
    *,
    tol_pct: float = 0.60,
    near_price_pct: float = 0.50,
) -> List[Dict[str, Any]]:
    """
    计算分钟级 (1m/5m/15m/65m/4h) 与日K (1d) 撑压天梯的共振区：
    - 支撑共振：分钟级 S1 与日K S1 / SL / S2 价差 <= tol_pct
    - 压力共振：分钟级 R1 与日K R1 / R2 价差 <= tol_pct
    """
    if not isinstance(intraday_sr, dict) or not isinstance(daily_sr, dict):
        return []
    intra_tf = str(intraday_sr.get("tf") or "").strip().lower()
    if intra_tf in ("1d", "1w"):
        return []

    price = None
    try:
        cand_p = current_price if current_price is not None else intraday_sr.get("anchor_close")
        if cand_p is not None and math.isfinite(float(cand_p)) and float(cand_p) > 0:
            price = float(cand_p)
    except Exception:
        price = None

    digits = 3 if (price is not None and price < 10.0) else 2
    out: List[Dict[str, Any]] = []

    def _check_side(
        side: str,
        intra_key: str,
        daily_candidates: Sequence[Tuple[str, str]],
    ) -> None:
        raw_iv = intraday_sr.get(intra_key)
        if not isinstance(raw_iv, (int, float)) or not math.isfinite(float(raw_iv)) or float(raw_iv) <= 0:
            return
        iv = float(raw_iv)
        best: Optional[Dict[str, Any]] = None
        for d_field, d_label in daily_candidates:
            raw_dv = daily_sr.get(d_field)
            if not isinstance(raw_dv, (int, float)) or not math.isfinite(float(raw_dv)) or float(raw_dv) <= 0:
                continue
            dv = float(raw_dv)
            mid = (iv + dv) / 2.0
            diff_pct = abs(iv - dv) / mid * 100.0 if mid > 0 else 999.0
            if diff_pct <= tol_pct:
                z_lo, z_hi = min(iv, dv), max(iv, dv)
                p_dist_pct = None
                in_or_near = False
                if price is not None and price > 0:
                    if z_lo <= price <= z_hi:
                        p_dist_pct = 0.0
                        in_or_near = True
                    else:
                        edge = z_lo if price < z_lo else z_hi
                        p_dist_pct = round(abs(price - edge) / price * 100.0, 2)
                        in_or_near = p_dist_pct <= near_price_pct
                rec = {
                    "side": side,
                    "intraday_tf": intra_tf or "intraday",
                    "intraday_key": intra_key.upper(),
                    "intraday_level": _clean_float(iv, digits),
                    "daily_key": d_label,
                    "daily_level": _clean_float(dv, digits),
                    "zone": [_clean_float(z_lo, digits), _clean_float(z_hi, digits)],
                    "diff_pct": round(diff_pct, 2),
                    "price_dist_pct": p_dist_pct,
                    "price_in_or_near": bool(in_or_near),
                }
                if best is None or diff_pct < best["diff_pct"]:
                    best = rec
        if best is not None:
            out.append(best)

    _check_side("support", "s1", (("s1", "日K S1"), ("sl", "日K SL"), ("s2", "日K S2")))
    _check_side("resistance", "r1", (("r1", "日K R1"), ("r2", "日K R2")))
    return out


def normalize_yf_symbol(symbol: str) -> str:
    """规范化 Yahoo Finance 代码（如 BRK.B -> BRK-B）。"""
    return str(symbol or "").strip().upper().replace(".", "-")


def _clean_float(val: Any, digits: int = 2, default: float = 0.0) -> float:
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return round(f, digits)
    except Exception:
        return default


def _normalize_ohlcv_df(df: pd.DataFrame) -> pd.DataFrame:
    if df is None or len(df) == 0:
        return pd.DataFrame()
    work = df.copy()
    if isinstance(work.columns, pd.MultiIndex):
        work.columns = [c[0] for c in work.columns]
    col_map = {str(c).strip().lower(): c for c in work.columns}
    rename = {}
    for target in ("open", "high", "low", "close", "volume"):
        if target in col_map:
            rename[col_map[target]] = target
    work = work.rename(columns=rename)
    required = ["open", "high", "low", "close", "volume"]
    if any(c not in work.columns for c in required):
        return pd.DataFrame()
    work = work[required].copy()
    for c in required:
        work[c] = pd.to_numeric(work[c], errors="coerce")
    work = work.dropna(subset=["close"]).copy()
    if len(work) == 0:
        return pd.DataFrame()
    work["open"] = work["open"].fillna(work["close"])
    work["high"] = work["high"].fillna(work[["open", "close"]].max(axis=1))
    work["low"] = work["low"].fillna(work[["open", "close"]].min(axis=1))
    work["volume"] = work["volume"].fillna(0.0).clip(lower=0.0)
    work.index = pd.to_datetime(work.index)
    if getattr(work.index, "tz", None) is not None:
        work.index = work.index.tz_convert("America/New_York").tz_localize(None)
    work = work.sort_index()
    work = work[~work.index.duplicated(keep="last")]
    return work


def _pct_change_n(series: pd.Series, n: int) -> float:
    if len(series) <= n:
        base = float(series.iloc[0]) if len(series) > 0 else 0.0
    else:
        base = float(series.iloc[-1 - n])
    last = float(series.iloc[-1]) if len(series) > 0 else 0.0
    if base <= 0:
        return 0.0
    return (last / base - 1.0) * 100.0


def _ytd_change(series: pd.Series) -> float:
    if len(series) < 2:
        return 0.0
    last_dt = series.index[-1]
    prev_year = series[series.index.year < last_dt.year]
    base = float(prev_year.iloc[-1]) if len(prev_year) > 0 else float(series.iloc[0])
    last = float(series.iloc[-1])
    if base <= 0:
        return 0.0
    return (last / base - 1.0) * 100.0


def _classify_stage(
    close_val: float,
    ema50_val: float,
    ema200_val: float,
    ema200_prev20: float,
) -> int:
    slope_pct = ((ema200_val / ema200_prev20) - 1.0) * 100.0 if ema200_prev20 > 0 else 0.0
    if close_val > ema50_val and ema50_val > ema200_val and slope_pct > -0.15:
        return 2
    if close_val < ema50_val and ema50_val < ema200_val and slope_pct <= 0.15:
        return 4
    if close_val < ema50_val and close_val >= ema200_val * 0.96:
        return 3
    if close_val >= ema50_val and ema50_val <= ema200_val and (slope_pct > -0.6 or close_val >= ema200_val):
        return 1
    return 4 if close_val < ema200_val else 3


def _classify_volume_bar(
    close_val: float,
    open_val: float,
    prev_close: float,
    dollar_vol: float,
    dvol_ma20: float,
) -> Tuple[str, str]:
    if dvol_ma20 > 0 and dollar_vol >= 1.5 * dvol_ma20:
        is_up = close_val >= prev_close if prev_close > 0 else close_val >= open_val
        if is_up:
            return "BLUE", "mega_up"
        return "RED", "mega_down"
    if dvol_ma20 > 0 and dollar_vol <= 0.5 * dvol_ma20:
        return "PURPLE", "dry"
    return "NEUTRAL", "normal"


def _compute_bar_health_and_checkup(
    idx: int,
    df: pd.DataFrame,
    ema10: np.ndarray,
    ema20: np.ndarray,
    ema50: np.ndarray,
    ema200: np.ndarray,
    atr14: np.ndarray,
    vol_ma50: np.ndarray,
    dvol_ma20: np.ndarray,
    rs_ratio_arr: Optional[np.ndarray],
    opens_arr: Optional[np.ndarray] = None,
    highs_arr: Optional[np.ndarray] = None,
    lows_arr: Optional[np.ndarray] = None,
    closes_arr: Optional[np.ndarray] = None,
    vols_arr: Optional[np.ndarray] = None,
    dvols_arr: Optional[np.ndarray] = None,
    rets_arr: Optional[np.ndarray] = None,
) -> Dict[str, Any]:
    if opens_arr is None:
        opens_arr = df["open"].to_numpy(dtype=np.float64)
        highs_arr = df["high"].to_numpy(dtype=np.float64)
        lows_arr = df["low"].to_numpy(dtype=np.float64)
        closes_arr = df["close"].to_numpy(dtype=np.float64)
        vols_arr = df["volume"].to_numpy(dtype=np.float64)
        dvols_arr = closes_arr * vols_arr
        n_df = len(closes_arr)
        rets_arr = np.zeros(n_df, dtype=np.float64)
        if n_df > 1:
            pc = closes_arr[:-1]
            vp = pc > 0
            rets_arr[1:] = np.where(vp, ((closes_arr[1:] / np.where(vp, pc, 1.0)) - 1.0) * 100.0, 0.0)

    assert highs_arr is not None and lows_arr is not None and closes_arr is not None
    assert vols_arr is not None and dvols_arr is not None and rets_arr is not None

    close = float(closes_arr[idx])
    open_v = float(opens_arr[idx])
    high = float(highs_arr[idx])
    low = float(lows_arr[idx])
    vol = float(vols_arr[idx])
    prev_close = float(closes_arr[idx - 1]) if idx > 0 else open_v
    prev_high = float(highs_arr[idx - 1]) if idx > 0 else high
    prev_low = float(lows_arr[idx - 1]) if idx > 0 else low

    e10 = float(ema10[idx])
    e20 = float(ema20[idx])
    e50 = float(ema50[idx])
    e200 = float(ema200[idx])
    prev_e10 = float(ema10[idx - 1]) if idx > 0 else e10
    prev_e20 = float(ema20[idx - 1]) if idx > 0 else e20
    prev_e50 = float(ema50[idx - 1]) if idx > 0 else e50
    prev_e200 = float(ema200[idx - 1]) if idx > 0 else e200
    e200_20d_ago = float(ema200[max(0, idx - 20)])

    atr = float(atr14[idx]) if atr14[idx] > 0 else max(close * 0.02, 1e-6)
    prev_atr = float(atr14[idx - 1]) if idx > 0 and atr14[idx - 1] > 0 else atr
    vma50 = float(vol_ma50[idx])
    dvma20 = float(dvol_ma20[idx])
    dvol = close * vol
    bar_range = max(high - low, 1e-6)
    close_pos = (close - low) / bar_range
    ret_1d_pct = ((close / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0

    good: List[str] = []
    bad: List[str] = []

    # 均线事件（严格事件驱动：仅记录首次上穿/下破，不连续多日复读持仓状态）
    if idx > 0:
        if close > e10 and prev_close <= prev_e10:
            good.append("收盘重回 10 日线")
        elif close < e10 and prev_close >= prev_e10:
            bad.append("收盘跌破 10 日线")

        if close > e20 and prev_close <= prev_e20:
            good.append("站上 20 日线")
        elif close < e20 and prev_close >= prev_e20:
            bad.append("跌破 20 日线")

        if close > e50 and prev_close <= prev_e50:
            good.append("突破 50 日中线")
        elif close < e50 and prev_close >= prev_e50:
            bad.append("跌破 50 日中线")

        if close > e200 and prev_close <= prev_e200:
            good.append("站上 200 日牛熊线")
        elif close < e200 and prev_close >= prev_e200:
            bad.append("失守 200 日牛熊线")

        bull_stack = close > e10 > e20 > e50
        prev_bull_stack = prev_close > prev_e10 > prev_e20 > prev_e50
        if bull_stack and not prev_bull_stack:
            good.append("均线刚成多头排列 (10>20>50)")

    # 成交额与量价异动事件（严格 <= idx 因果窗口，兼容美元成交额倍率）
    vol_color, vol_tier = _classify_volume_bar(close, open_v, prev_close, dvol, dvma20)
    rvol_x = (vol / vma50) if vma50 > 0 else 1.0
    dvol_ratio = (dvol / dvma20) if dvma20 > 0 else 1.0

    # 50 日枢轴突破 / 52 周新高（严格仅看历史 [:idx]）
    if idx >= 20:
        prev_50_high = float(np.max(highs_arr[max(0, idx - 50) : idx]))
        prev_252_high = float(np.max(highs_arr[max(0, idx - 252) : idx]))
        if close > prev_50_high and prev_close <= prev_50_high:
            good.append(f"枢轴突破 50 日新高 ({rvol_x:.1f}x)")
        elif high >= prev_252_high * 0.999 and prev_high < prev_252_high * 0.999 and close > prev_close:
            good.append("创 52 周新高")

    prev_50_max_vol = float(np.max(vols_arr[max(0, idx - 50) : idx])) if idx >= 10 else 0.0
    if idx >= 10 and vol > prev_50_max_vol > 0 and close > prev_close:
        good.append(f"50 日最大量上涨 ({rvol_x:.1f}x)")
    elif idx >= 10 and vol > prev_50_max_vol > 0 and close < prev_close:
        bad.append(f"50 日最大量下跌 ({rvol_x:.1f}x)")
    elif vol_tier == "mega_up":
        good.append(f"放量上攻 ({rvol_x:.1f}x)")
    elif vol_tier == "mega_down":
        bad.append(f"放量下跌 ({rvol_x:.1f}x)")
    elif vol_tier == "dry" and close >= prev_close * 0.992 and close > e20 and abs(close - e10) / atr <= 1.2:
        good.append("缩量地量企稳")

    if idx >= 15:
        r_start = max(1, idx - 50)
        prior_rets_slice = rets_arr[r_start:idx]
        valid_r_mask = closes_arr[r_start - 1 : idx - 1] > 0
        if np.any(valid_r_mask):
            valid_rets = prior_rets_slice[valid_r_mask]
            if ret_1d_pct >= 3.0 and ret_1d_pct > float(np.max(valid_rets)):
                good.append(f"50 日最大单日涨幅 (+{ret_1d_pct:.1f}%)")
            elif ret_1d_pct <= -3.0 and ret_1d_pct < float(np.min(valid_rets)):
                bad.append(f"50 日最大单日跌幅 ({ret_1d_pct:.1f}%)")
            elif ret_1d_pct >= 4.0 and close_pos >= 0.65:
                good.append(f"单日强势拉升 (+{ret_1d_pct:.1f}%)")
            elif ret_1d_pct <= -4.0 and close_pos <= 0.35:
                bad.append(f"单日显著杀跌 ({ret_1d_pct:.1f}%)")

    # 向上 / 向下跳空未补
    if idx > 0 and low > prev_high * 1.002 and close > prev_close:
        good.append("向上跳空未补")
    if idx > 0 and high < prev_low * 0.998:
        bad.append("向下跳空未补")

    # 相对强度线 50 日新高
    if rs_ratio_arr is not None and idx >= 20:
        prev_50_rs = float(np.max(rs_ratio_arr[max(0, idx - 50) : idx]))
        if float(rs_ratio_arr[idx]) > prev_50_rs and close > prev_close:
            good.append("相对强度线 50 日新高")

    # Pocket Pivot（收涨且量或成交额大于近 10 日下跌日最大量/最大成交额）
    pocket_pivot = False
    if idx >= 5 and close > prev_close and close >= e10 and vol > 0:
        win_start = max(1, idx - 10)
        down_mask = closes_arr[win_start:idx] < closes_arr[win_start - 1 : idx - 1]
        if np.any(down_mask):
            max_down_vol = float(np.max(vols_arr[win_start:idx][down_mask]))
            max_down_dvol = float(np.max(dvols_arr[win_start:idx][down_mask]))
            if vol > max_down_vol or (dvol >= 1.10 * max_down_dvol and dvol_ratio >= 1.15):
                pocket_pivot = True
                good.append("满足 Pocket Pivot 口袋支点")

    # 外包反转日
    if idx > 0 and low < prev_low and high > prev_high and close > prev_close and close > open_v:
        good.append("外包日强势反包")

    # 高位放量长上影滞涨
    upper_wick = high - max(open_v, close)
    if rvol_x >= 1.5 and (upper_wick / bar_range) >= 0.55 and close_pos <= 0.35 and close > e20:
        bad.append("放量长上影滞涨")

    # 乖离过大警示（仅首次跨过 3.0 ATR 时触发，避免连续多日刷屏）
    ext_atr = (close - e10) / atr if atr > 0 else 0.0
    prev_ext_atr = (prev_close - prev_e10) / prev_atr if prev_atr > 0 else 0.0
    if ext_atr >= 3.0 and (idx == 0 or prev_ext_atr < 3.0):
        bad.append(f"距 10EMA 乖离偏高 (+{ext_atr:.1f} ATR)")

    stage = _classify_stage(close, e50, e200, e200_20d_ago)

    # 三绿判定（趋势绿 + 动量绿 + 量价绿）
    trend_green = close > e10 and e10 > e20 and close > e50
    rs_up = True
    if rs_ratio_arr is not None and idx >= 10:
        rs_up = bool(rs_ratio_arr[idx] >= rs_ratio_arr[idx - 10])
    else:
        rs_up = close >= float(closes_arr[max(0, idx - 10)])
    momentum_green = rs_up and e50 >= float(ema50[max(0, idx - 5)])
    vol_price_green = (close >= prev_close and rvol_x >= 0.85) or (
        close < prev_close and rvol_x <= 0.95
    )
    is_triple_green = bool(trend_green and momentum_green and vol_price_green)

    # 日线原始候选条件（v3.2b 纯因果白盒规则，由波段状态机做持仓与冷却去重）
    bar_range = max(high - low, 1e-6)
    close_pos = (close - low) / bar_range
    ret_1d_pct = ((close / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0
    atr_pct = (atr / close) * 100.0 if close > 0 else 2.0
    close_5d_ago = float(df["close"].iloc[idx - 5]) if idx >= 5 else prev_close
    ret_5d = ((close / close_5d_ago) - 1.0) * 100.0 if close_5d_ago > 0 else 0.0
    high_ext_atr = (high - e10) / atr if atr > 0 else 0.0

    prev_below_ma = prev_close <= prev_e10 or prev_close <= prev_e20 or prev_close <= prev_e50
    reclaim_launch = bool(
        stage == 2
        and prev_below_ma
        and close > e10 > e20 > e50
        and close_pos >= 0.65
        and (rvol_x >= 1.10 or dvol_ratio >= 1.15)
    )
    recent_below_stack = any(
        float(closes_arr[k]) <= float(ema50[k]) or float(ema10[k]) < float(ema20[k])
        for k in range(max(0, idx - 3), idx)
    )
    fresh_stage2_launch = bool(
        stage == 2
        and recent_below_stack
        and close > e10
        and close > e20
        and close > e50
        and e10 >= e20 * 0.995
        and close > prev_close
        and close_pos >= 0.70
        and (rvol_x >= 1.15 or dvol_ratio >= 1.15)
    )
    ext_limit = 2.50 if (reclaim_launch or fresh_stage2_launch) else 2.25
    vol_ok = bool(pocket_pivot or rvol_x >= 1.35 or dvol_ratio >= 1.35 or reclaim_launch or fresh_stage2_launch)
    base_raw_buy = bool(
        stage == 2
        and close > e10
        and close > e20
        and close > e50
        and e10 >= e20 * 0.995
        and close > prev_close
        and close_pos >= 0.50
        and ext_atr <= ext_limit
        and vol_ok
    )
    ema10_up = e10 > float(ema10[max(0, idx - 3)])
    ema20_ok = (e20 >= float(ema20[max(0, idx - 5)])) or (close > e20 and close > e50 and e10 > e20)
    prior_10d_max = float(np.max(closes_arr[max(0, idx - 10) : idx])) if idx > 0 else close
    breakout_ok = (close >= prior_10d_max * 0.998) or reclaim_launch or fresh_stage2_launch
    thrust_ok = ret_1d_pct >= max(0.80, 0.45 * atr_pct)

    # V1-At200 早二阶段底部突破通道（纯因果零未来函数）：
    # 仅针对 EMA50 尚未金叉 EMA200 的底部反转标的，要求短中多头排列 + 50EMA 企稳上拐 + 站上 200EMA + 强量破 20 日新高
    e50_5d_ago = float(ema50[max(0, idx - 5)])
    prior_20d_max = float(np.max(closes_arr[max(0, idx - 20) : idx])) if idx > 0 else close
    vol_strong_s1 = bool((pocket_pivot and max(rvol_x, dvol_ratio) >= 1.25) or max(rvol_x, dvol_ratio) >= 1.50)
    early_stage2_buy = bool(
        stage != 2
        and close > e10 > e20 > e50
        and e50 >= e50_5d_ago
        and close >= e200
        and close > prev_close
        and close_pos >= 0.60
        and ext_atr <= 2.25
        and vol_strong_s1
        and close >= prior_20d_max * 0.998
        and ema10_up
        and thrust_ok
    )
    raw_buy = bool((base_raw_buy and ema10_up and ema20_ok and breakout_ok and thrust_ok) or early_stage2_buy)

    raw_trim = bool(
        close > e10
        and e10 > e20
        and close > e50
        and (
            ext_atr >= 1.95
            or (ext_atr >= 1.65 and ret_5d >= 12.0)
            or (ext_atr >= 1.50 and high_ext_atr >= 2.10 and rvol_x >= 1.25 and close_pos < 0.45)
        )
    )
    ma_good_state = int(close > e10) + int(close > e20) + int(close > e50) + int(close > e10 > e20 > e50)
    ma_bad_state = int(close < e10) + int(close < e20) + int(close < e50)
    sig_good_cnt = len(good) + ma_good_state
    sig_bad_cnt = len(bad) + ma_bad_state

    break_20_depth_ok = (e20 - close) >= max(e20 * 0.006, 0.25 * atr)
    raw_sell = bool(
        (close < e20 and break_20_depth_ok and rvol_x >= 1.25 and close < prev_close and close_pos < 0.55)
        or (close < e50 and prev_close >= prev_e50)
        or (close < e20 and break_20_depth_ok and sig_bad_cnt >= 3 and sig_bad_cnt > sig_good_cnt)
        or (close < e20 and prev_close < prev_e20 and close < prev_close and sig_bad_cnt >= 2)
    )
    signal: Optional[str] = "BUY" if raw_buy else "TRIM" if raw_trim else "SELL" if raw_sell else None

    # 健康三线（多空力 / 入场风险 / 技术评级）
    momentum_score = 0.0
    momentum_score += 4.0 if close > e10 else -4.0
    momentum_score += 4.0 if close > e20 else -4.0
    momentum_score += 4.0 if close > e50 else -4.0
    momentum_score += 3.0 if close > e200 else -3.0
    momentum_score += max(-5.0, min(5.0, (sig_good_cnt - sig_bad_cnt) * 1.5))

    entry_risk = 5.0
    if ext_atr > 1.5:
        entry_risk += min(4.5, (ext_atr - 1.5) * 2.0)
    elif 0.0 <= ext_atr <= 1.2 and stage == 2:
        entry_risk -= 2.0
    if close < e20:
        entry_risk += 2.0
    entry_risk_i = int(max(1, min(10, round(entry_risk))))

    if stage == 2 and momentum_score >= 8:
        tech_grade = "A"
    elif momentum_score >= 3:
        tech_grade = "B"
    elif momentum_score >= -3:
        tech_grade = "C"
    elif momentum_score >= -9:
        tech_grade = "D"
    else:
        tech_grade = "E"

    if stage == 2 and close > e20 and momentum_score >= 5:
        health = "HEALTHY"
    elif momentum_score >= -3 and close > e200:
        health = "WATCH"
    else:
        health = "WEAK"

    return {
        "vol_color": vol_color,
        "vol_tier": vol_tier,
        "pocket_pivot": pocket_pivot,
        "signal": signal,
        "raw_buy": raw_buy,
        "raw_trim": raw_trim,
        "raw_sell": raw_sell,
        "stage": stage,
        "ext_atr": ext_atr,
        "atr": atr,
        "atr_pct": atr_pct,
        "close_pos": close_pos,
        "low": low,
        "prev_close": prev_close,
        "is_triple_green": is_triple_green,
        "checkup": {"good": good, "bad": bad},
        "health_bands": {
            "momentum_score": _clean_float(momentum_score, 1),
            "entry_risk": entry_risk_i,
            "tech_grade": tech_grade,
            "health": health,
        },
    }


def compute_daily_indicators(
    raw_df: pd.DataFrame,
    spy_close: Optional[pd.Series] = None,
    include_bars: bool = False,
    symbol: str = "",
) -> Optional[Dict[str, Any]]:
    """
    计算单只美股全套日线指标、日线信号、四色成交额与逐日体检历史数组。
    数据不足 25 个交易日时返回 None。
    """
    df = _normalize_ohlcv_df(raw_df)
    if len(df) < 25:
        return None

    close_s = df["close"]
    high_s = df["high"]
    low_s = df["low"]
    open_s = df["open"]
    vol_s = df["volume"]

    ema10_s = close_s.ewm(span=10, adjust=False).mean()
    ema20_s = close_s.ewm(span=20, adjust=False).mean()
    ema50_s = close_s.ewm(span=50, adjust=False).mean()
    ema200_s = close_s.ewm(span=200, adjust=False).mean()
    sma50_s = close_s.rolling(50, min_periods=1).mean()
    sma200_s = close_s.rolling(200, min_periods=1).mean()

    prev_close_s = close_s.shift(1).fillna(open_s)
    tr_s = pd.concat(
        [
            (high_s - low_s).abs(),
            (high_s - prev_close_s).abs(),
            (low_s - prev_close_s).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14_s = tr_s.rolling(14, min_periods=1).mean()
    daily_range_pct = ((high_s - low_s) / close_s.replace(0, np.nan)).fillna(0.0) * 100.0
    adr20_s = daily_range_pct.rolling(20, min_periods=1).mean()

    dvol_s = close_s * vol_s
    dvol_ma20_s = dvol_s.rolling(20, min_periods=1).mean()
    vol_ma50_s = vol_s.rolling(50, min_periods=1).mean()

    rs_ratio_arr: Optional[np.ndarray] = None
    if spy_close is not None and len(spy_close) >= 20:
        spy_aligned = spy_close.reindex(df.index).ffill()
        valid_spy = spy_aligned.replace(0, np.nan)
        rs_s = (close_s / valid_spy).ffill()
        rs_ratio_arr = rs_s.to_numpy(dtype=float)

    ema10_arr = ema10_s.to_numpy(dtype=float)
    ema20_arr = ema20_s.to_numpy(dtype=float)
    ema50_arr = ema50_s.to_numpy(dtype=float)
    ema200_arr = ema200_s.to_numpy(dtype=float)
    atr14_arr = atr14_s.to_numpy(dtype=float)
    vol_ma50_arr = vol_ma50_s.to_numpy(dtype=float)
    dvol_ma20_arr = dvol_ma20_s.to_numpy(dtype=float)

    n_rows = len(df)
    opens_arr = df["open"].to_numpy(dtype=np.float64)
    highs_arr = df["high"].to_numpy(dtype=np.float64)
    lows_arr = df["low"].to_numpy(dtype=np.float64)
    closes_arr = df["close"].to_numpy(dtype=np.float64)
    vols_arr = df["volume"].to_numpy(dtype=np.float64)
    dvols_arr = closes_arr * vols_arr
    rets_arr = np.zeros(n_rows, dtype=np.float64)
    if n_rows > 1:
        prev_c_arr = closes_arr[:-1]
        valid_prev = prev_c_arr > 0
        rets_arr[1:] = np.where(
            valid_prev,
            ((closes_arr[1:] / np.where(valid_prev, prev_c_arr, 1.0)) - 1.0) * 100.0,
            0.0,
        )
    start_bar_idx = max(0, n_rows - 260) if include_bars else max(0, n_rows - 95)

    bars_out: List[Dict[str, Any]] = []
    triple_green_flags: List[bool] = []
    last_bar_eval: Optional[Dict[str, Any]] = None

    # 波段状态机转换（v3.2b 纯因果闭环）：
    # - BUY：需空仓 + SELL 后 5 日防反手抖动
    # - TRIM：严格仅在持仓中（BUY 之后、SELL 之前）触发，持仓 >= 4 日、5 日冷却、实质浮盈、且高于前次 TRIM >= 2%
    # - SELL：持仓前 3 日仅硬止损（close < buy_day_low*0.99 且破 10EMA / 有效破 50EMA / 跌超 1.5*ATR）；第 4 日起走正常破位；空仓仅长期多头(>15日)首次破位触发 1 次
    in_position = False
    last_buy_idx = -999
    last_trim_idx = -999
    last_sell_idx = -999
    buy_price = 0.0
    buy_day_low = 0.0
    last_trim_price = 0.0
    had_standalone_sell = False
    consec_bull_trend = 0

    for idx in range(n_rows):
        c_v = float(closes_arr[idx])
        ev = _compute_bar_health_and_checkup(
            idx=idx,
            df=df,
            ema10=ema10_arr,
            ema20=ema20_arr,
            ema50=ema50_arr,
            ema200=ema200_arr,
            atr14=atr14_arr,
            vol_ma50=vol_ma50_arr,
            dvol_ma20=dvol_ma20_arr,
            rs_ratio_arr=rs_ratio_arr,
            opens_arr=opens_arr,
            highs_arr=highs_arr,
            lows_arr=lows_arr,
            closes_arr=closes_arr,
            vols_arr=vols_arr,
            dvols_arr=dvols_arr,
            rets_arr=rets_arr,
        )
        e10_v = float(ema10_arr[idx])
        e50_v = float(ema50_arr[idx])
        prev_e50_v = float(ema50_arr[idx - 1]) if idx > 0 else e50_v
        prev_c_v = float(ev["prev_close"])
        close_pos_v = float(ev["close_pos"])
        atr_v = float(ev["atr"])
        atr_pct_v = float(ev["atr_pct"])

        bull_trend_day = bool(
            ev["stage"] == 2
            and c_v > e10_v
            and c_v > float(ema20_arr[idx])
            and c_v > e50_v
        )
        if bull_trend_day:
            consec_bull_trend += 1
            if consec_bull_trend >= 15:
                had_standalone_sell = False

        state_signal: Optional[str] = None
        if ev["raw_buy"] and (not in_position) and (idx - last_sell_idx >= 5):
            state_signal = "BUY"
            in_position = True
            had_standalone_sell = False
            last_buy_idx = idx
            buy_price = c_v
            buy_day_low = float(ev["low"])
            last_trim_price = 0.0
            last_trim_idx = -999
        elif in_position:
            days_held = idx - last_buy_idx
            gain_from_buy_pct = ((c_v / buy_price) - 1.0) * 100.0 if buy_price > 0 else 0.0
            profit_cushion_ok = gain_from_buy_pct >= max(5.0, 1.80 * atr_pct_v)
            higher_tier_ok = (last_trim_price <= 0.0) or (c_v >= last_trim_price * 1.02)
            hard_stop = bool(
                (c_v < buy_day_low * 0.99 and c_v < e10_v)
                or (c_v < e50_v and prev_c_v >= prev_e50_v)
                or (c_v < e50_v and c_v < prev_c_v and close_pos_v < 0.45)
                or (atr_v > 0 and (buy_price - c_v) >= 1.50 * atr_v)
            )
            if hard_stop or (days_held >= 4 and ev["raw_sell"]):
                state_signal = "SELL"
                in_position = False
                had_standalone_sell = False
                consec_bull_trend = 0
                last_sell_idx = idx
                buy_price = 0.0
                buy_day_low = 0.0
                last_trim_price = 0.0
            elif (
                ev["raw_trim"]
                and days_held >= 4
                and (idx - last_trim_idx >= 5)
                and profit_cushion_ok
                and higher_tier_ok
            ):
                state_signal = "TRIM"
                last_trim_idx = idx
                last_trim_price = c_v
        elif (
            ev["raw_sell"]
            and (not had_standalone_sell)
            and (idx - last_sell_idx >= 15)
            and consec_bull_trend >= 15
        ):
            state_signal = "SELL"
            had_standalone_sell = True
            consec_bull_trend = 0
            last_sell_idx = idx

        if not bull_trend_day:
            consec_bull_trend = 0

        ev["signal"] = state_signal
        last_bar_eval = ev
        triple_green_flags.append(bool(ev["is_triple_green"]))

        if include_bars and idx >= start_bar_idx:
            c_v = float(close_s.iloc[idx])
            v_v = float(vol_s.iloc[idx])
            bars_out.append(
                {
                    "time": df.index[idx].strftime("%Y-%m-%d"),
                    "open": _clean_float(open_s.iloc[idx], 2),
                    "high": _clean_float(high_s.iloc[idx], 2),
                    "low": _clean_float(low_s.iloc[idx], 2),
                    "close": _clean_float(c_v, 2),
                    "volume": int(round(v_v)),
                    "dollar_vol": _clean_float(c_v * v_v, 0),
                    "vol_color": ev["vol_color"],
                    "vol_tier": ev["vol_tier"],
                    "ema10": _clean_float(ema10_arr[idx], 2),
                    "ema20": _clean_float(ema20_arr[idx], 2),
                    "ema50": _clean_float(ema50_arr[idx], 2),
                    "ema200": _clean_float(ema200_arr[idx], 2),
                    "signal": ev["signal"],
                    "pocket_pivot": bool(ev["pocket_pivot"]),
                    "triple_green": bool(ev["is_triple_green"]),
                    "health_bands": ev["health_bands"],
                    "checkup": ev["checkup"],
                }
            )

    last_close = float(close_s.iloc[-1])
    last_ema10 = float(ema10_arr[-1])
    last_ema20 = float(ema20_arr[-1])
    last_ema50 = float(ema50_arr[-1])
    last_ema200 = float(ema200_arr[-1])
    last_atr14 = float(atr14_arr[-1])
    last_vol = float(vol_s.iloc[-1])
    last_vma50 = float(vol_ma50_arr[-1])
    last_dvol_ma20 = float(dvol_ma20_arr[-1])

    win_52w = high_s.iloc[max(0, n_rows - 252) :]
    high_52w = float(win_52w.max()) if len(win_52w) > 0 else last_close
    dist_52wh = ((last_close / high_52w) - 1.0) * 100.0 if high_52w > 0 else 0.0
    dist_10ema = ((last_close / last_ema10) - 1.0) * 100.0 if last_ema10 > 0 else 0.0
    ext_atr = ((last_close - last_ema10) / last_atr14) if last_atr14 > 0 else 0.0

    # 紧度原始因子（越低代表波动越收缩，后续做反向横截面百分位）
    atr5 = float(tr_s.iloc[-5:].mean())
    atr20 = float(tr_s.iloc[-20:].mean())
    atr_ratio = (atr5 / atr20) if atr20 > 0 else 1.0
    std10 = float(close_s.iloc[-10:].std() or 0.0)
    std_pct = (std10 / last_close) if last_close > 0 else 0.1
    tight_raw = 0.65 * atr_ratio + 0.35 * (std_pct * 25.0)

    # 多周期相对 SPY 强度
    ret_3m = _pct_change_n(close_s, 63)
    ret_6m = _pct_change_n(close_s, 126)
    ret_9m = _pct_change_n(close_s, 189)
    ret_12m = _pct_change_n(close_s, 252)
    if spy_close is not None and len(spy_close) >= 25:
        spy_aligned = spy_close.reindex(df.index).ffill()
        spy_weighted = (
            0.40 * _pct_change_n(spy_aligned, 63)
            + 0.20 * _pct_change_n(spy_aligned, 126)
            + 0.20 * _pct_change_n(spy_aligned, 189)
            + 0.20 * _pct_change_n(spy_aligned, 252)
        )
    else:
        spy_weighted = 0.0
    raw_rs = (0.40 * ret_3m + 0.20 * ret_6m + 0.20 * ret_9m + 0.20 * ret_12m) - spy_weighted

    # 均线多头排列结构分 (0–100)
    ma_score = 0.0
    if last_close > last_ema10:
        ma_score += 20.0
    if last_ema10 > last_ema20:
        ma_score += 20.0
    if last_ema20 > last_ema50:
        ma_score += 20.0
    if last_ema50 > last_ema200:
        ma_score += 20.0
    if last_close > last_ema200:
        ma_score += 20.0

    # 三绿连续天数与近 90 日占比
    tg_streak = 0
    for flag in reversed(triple_green_flags):
        if flag:
            tg_streak += 1
        else:
            break
    recent90 = triple_green_flags[-90:]
    tg_90d_pct = (sum(1 for x in recent90 if x) / len(recent90) * 100.0) if recent90 else 0.0

    sparkline_7d = [_clean_float(x, 2) for x in close_s.iloc[-7:].tolist()]
    sparkline_20d = [_clean_float(x, 2) for x in close_s.iloc[-20:].tolist()]
    low_5d = float(low_s.iloc[-5:].min())
    atr_stop_short = max(low_5d, last_close - 1.5 * last_atr14)
    atr_stop_mid = last_close - 2.5 * last_atr14
    rvol_pct = (last_vol / last_vma50 * 100.0) if last_vma50 > 0 else 100.0

    last_sma50 = float(sma50_s.iloc[-1])
    cur_bull_align = bool(last_close > last_ema10 > last_ema20 > last_sma50)
    if n_rows >= 2:
        prev_close_v = float(close_s.iloc[-2])
        prev_ema10_v = float(ema10_arr[-2])
        prev_ema20_v = float(ema20_arr[-2])
        prev_sma50_v = float(sma50_s.iloc[-2])
        prev_bull_align = bool(prev_close_v > prev_ema10_v > prev_ema20_v > prev_sma50_v)
    else:
        prev_bull_align = False
    ma_bull_first_day = bool(cur_bull_align and not prev_bull_align)

    cur_health = str(last_bar_eval["health_bands"]["health"])
    near_pullback = bool(cur_health == "HEALTHY" and abs(dist_10ema) <= 3.5)

    rs_new_high = False
    if rs_ratio_arr is not None and len(rs_ratio_arr) >= 20:
        rs_win = rs_ratio_arr[max(0, len(rs_ratio_arr) - 252) :]
        rs_max = float(np.nanmax(rs_win)) if len(rs_win) > 0 else 0.0
        rs_cur = float(rs_ratio_arr[-1])
        if rs_max > 0 and np.isfinite(rs_cur):
            rs_new_high = bool(rs_cur >= 0.995 * rs_max)
    rs_leading = bool(rs_new_high and dist_52wh < -2.0)

    assert last_bar_eval is not None
    last_dt_str = df.index[-1].strftime("%Y-%m-%d")
    return {
        "price": _clean_float(last_close, 2),
        "chg_1d": _clean_float(_pct_change_n(close_s, 1), 2),
        "chg_1w": _clean_float(_pct_change_n(close_s, 5), 2),
        "chg_1m": _clean_float(_pct_change_n(close_s, 21), 2),
        "chg_3m": _clean_float(ret_3m, 2),
        "chg_ytd": _clean_float(_ytd_change(close_s), 2),
        "vol_ratio": _clean_float(rvol_pct, 1),
        "vol_tier": last_bar_eval["vol_tier"],
        "vol_color": last_bar_eval["vol_color"],
        "stage": int(last_bar_eval["stage"]),
        "health": cur_health,
        "health_bands": last_bar_eval["health_bands"],
        "signal": last_bar_eval["signal"],
        "signal_date": last_dt_str if last_bar_eval["signal"] else None,
        "last_bar_date": last_dt_str,
        "pocket_pivot": bool(last_bar_eval["pocket_pivot"]),
        "triple_green_days": int(tg_streak),
        "triple_green_90d_pct": _clean_float(tg_90d_pct, 1),
        "dist_52wh": _clean_float(dist_52wh, 2),
        "dist_10ema": _clean_float(dist_10ema, 2),
        "adr_20": _clean_float(adr20_s.iloc[-1], 2),
        "atr14": _clean_float(last_atr14, 3),
        "ema10": _clean_float(last_ema10, 2),
        "ema20": _clean_float(last_ema20, 2),
        "sma50": _clean_float(last_sma50, 2),
        "sma200": _clean_float(sma200_s.iloc[-1], 2),
        "avg_dvol_20d": _clean_float(last_dvol_ma20, 0),
        "extension_atr": _clean_float(ext_atr, 2),
        "atr_stop_short": _clean_float(atr_stop_short, 2),
        "atr_stop_mid": _clean_float(atr_stop_mid, 2),
        "ma_bull_first_day": ma_bull_first_day,
        "near_pullback": near_pullback,
        "rs_new_high": rs_new_high,
        "rs_leading": rs_leading,
        "sparkline_7d": sparkline_7d,
        "sparkline_20d": sparkline_20d,
        "_raw_rs": float(raw_rs),
        "_ma_score": float(ma_score),
        "_tight_raw": float(tight_raw),
        "sr_ladder": compute_sr_ladder(df, symbol=symbol),
        "bars": bars_out,
    }


def _percentile_ranks(values: List[float], higher_is_better: bool = True) -> List[int]:
    if not values:
        return []
    s = pd.Series(values, dtype=float)
    pct = s.rank(pct=True, ascending=higher_is_better, method="average")
    return [int(max(1, min(99, round(v * 98 + 1)))) for v in pct.tolist()]


def compute_cross_sectional_scores(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    全市场横截面百分位打分（rs_rating / zeno_score / tightness / industry_rank）。
    反向 ETF (`inverse_etf`) 单独保留基础指标，不污染多头横截面排名分布。
    """
    if not records:
        return []

    long_indices = [i for i, r in enumerate(records) if r.get("asset_type") != "inverse_etf"]
    if not long_indices:
        long_indices = list(range(len(records)))

    rs_vals = [float(records[i].get("_raw_rs", 0.0)) for i in long_indices]
    tight_vals = [float(records[i].get("_tight_raw", 1.0)) for i in long_indices]
    chg1m_vals = [float(records[i].get("chg_1m", 0.0)) for i in long_indices]
    rs_ranks = _percentile_ranks(rs_vals, higher_is_better=True)
    tight_ranks = _percentile_ranks(tight_vals, higher_is_better=False)
    as_ranks = _percentile_ranks(chg1m_vals, higher_is_better=True)

    composite_raw: List[float] = []
    for idx_pos, rec_idx in enumerate(long_indices):
        rec = records[rec_idx]
        rs_pct = float(rs_ranks[idx_pos])
        ma_s = float(rec.get("_ma_score", 0.0))
        dist_52 = max(-50.0, min(0.0, float(rec.get("dist_52wh", -25.0))))
        near_high_score = max(0.0, 100.0 + dist_52 * 2.0)
        comp = 0.50 * rs_pct + 0.30 * ma_s + 0.20 * near_high_score
        composite_raw.append(comp)
        rec["rs_rating"] = int(rs_ranks[idx_pos])
        rec["as_rating"] = int(as_ranks[idx_pos])
        rec["tightness"] = int(tight_ranks[idx_pos])

    zeno_ranks = _percentile_ranks(composite_raw, higher_is_better=True)
    for idx_pos, rec_idx in enumerate(long_indices):
        records[rec_idx]["zeno_score"] = int(zeno_ranks[idx_pos])

    # 反向 ETF 单独封顶兜底，不参与多头 Zeno 90+ 领涨榜；全池补充 vcp_score
    for rec in records:
        if rec.get("asset_type") == "inverse_etf":
            rec["rs_rating"] = min(65, int(rec.get("rs_rating", 50)))
            rec["as_rating"] = min(65, int(rec.get("as_rating", 50)))
            rec["tightness"] = int(max(1, min(60, round(50.0 / max(0.5, rec.get("_tight_raw", 1.0))))))
            rec["zeno_score"] = min(69, int(rec.get("zeno_score", 45)))
            rec["signal"] = None
        tight_val = int(rec.get("tightness", 50))
        vr_val = float(rec.get("vol_ratio", 100.0))
        vol_dry_bonus = 25 if vr_val <= 80.0 else 12 if vr_val <= 100.0 else 0
        rec["vcp_score"] = int(min(99, max(1, round(tight_val * 0.75 + vol_dry_bonus))))

    # 行业内 Zeno 分排名
    by_industry: Dict[str, List[Dict[str, Any]]] = {}
    for rec in records:
        if rec.get("asset_type") == "inverse_etf":
            rec["industry_rank"] = 0
            rec["industry_total"] = 0
            continue
        ind = str(rec.get("industry") or rec.get("sector") or "其他")
        by_industry.setdefault(ind, []).append(rec)

    for ind, grp in by_industry.items():
        grp_sorted = sorted(grp, key=lambda x: (-int(x.get("zeno_score", 0)), str(x.get("symbol", ""))))
        total_n = len(grp_sorted)
        for rank_i, rec in enumerate(grp_sorted, start=1):
            rec["industry_rank"] = rank_i
            rec["industry_total"] = total_n

    # 清理内部临时字段
    for rec in records:
        rec.pop("_raw_rs", None)
        rec.pop("_ma_score", None)
        rec.pop("_tight_raw", None)
        rec.pop("bars", None)

    return records


def _compute_distribution_days(df: pd.DataFrame, window: int = 25) -> Dict[str, Any]:
    norm = _normalize_ohlcv_df(df)
    if len(norm) < 2:
        return {"count": 0, "window": window, "dots": []}
    closes = norm["close"]
    vols = norm["volume"]
    rets = closes.pct_change() * 100.0
    prev_vols = vols.shift(1)

    dots: List[Dict[str, Any]] = []
    tail = norm.iloc[-window:]
    for dt in tail.index:
        r_pct = float(rets.loc[dt]) if pd.notna(rets.loc[dt]) else 0.0
        v_cur = float(vols.loc[dt])
        v_prv = float(prev_vols.loc[dt]) if pd.notna(prev_vols.loc[dt]) else 0.0
        is_dist = bool(r_pct <= -0.20 and v_prv > 0 and v_cur > v_prv)
        dots.append(
            {
                "date": dt.strftime("%Y-%m-%d"),
                "active": is_dist,
                "expired": False,
                "ret_pct": _clean_float(r_pct, 2),
            }
        )
    count = sum(1 for d in dots if d["active"])
    return {"count": int(count), "window": int(window), "dots": dots}


def compute_market_overview(
    spy_df: Optional[pd.DataFrame],
    qqq_df: Optional[pd.DataFrame],
    hyg_df: Optional[pd.DataFrame],
    lqd_df: Optional[pd.DataFrame],
    vix_df: Optional[pd.DataFrame],
    scored_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """生成严格对齐 v2 契约的 market_overview.json 载荷。"""
    long_stocks = [x for x in scored_items if x.get("asset_type") == "stock"]
    total_stocks = max(1, len(long_stocks))

    # 1. 趋势分 (SPY/QQQ 站上 10/20/50/200EMA)
    trend_score = 50
    if spy_df is not None and len(_normalize_ohlcv_df(spy_df)) >= 20:
        sp = _normalize_ohlcv_df(spy_df)["close"]
        e10 = float(sp.ewm(span=10, adjust=False).mean().iloc[-1])
        e20 = float(sp.ewm(span=20, adjust=False).mean().iloc[-1])
        e50 = float(sp.ewm(span=50, adjust=False).mean().iloc[-1])
        e200 = float(sp.ewm(span=200, adjust=False).mean().iloc[-1])
        c = float(sp.iloc[-1])
        pts = (25 if c > e10 else 0) + (25 if c > e20 else 0) + (25 if c > e50 else 0) + (25 if c > e200 else 0)
        trend_score = int(pts)

    # 2. 广度分 (池内站上 50EMA / 处于 S2 占比)
    above_50 = sum(1 for x in long_stocks if float(x.get("price", 0)) > float(x.get("sma50", 0)))
    breadth_score = int(max(0, min(100, round(above_50 / total_stocks * 100))))

    # 3. 信用分 (HYG/LQD 强弱)
    credit_score = 50
    if hyg_df is not None and lqd_df is not None:
        hn = _normalize_ohlcv_df(hyg_df)
        ln = _normalize_ohlcv_df(lqd_df)
        if len(hn) >= 21 and len(ln) >= 21:
            ratio = (hn["close"] / ln["close"].reindex(hn.index).ffill()).dropna()
            if len(ratio) >= 21:
                r20 = float(ratio.rolling(20).mean().iloc[-1])
                credit_score = int(max(10, min(95, round(50 + ((float(ratio.iloc[-1]) / r20) - 1.0) * 1800))))

    # 4. 波动分 (VIX 反向得分：VIX 越低分数越高)
    vol_score = 55
    if vix_df is not None:
        vn = _normalize_ohlcv_df(vix_df)
        if len(vn) >= 1:
            vix_val = float(vn["close"].iloc[-1])
            vol_score = int(max(5, min(95, round(115 - vix_val * 2.8))))

    # 5. 领导力分 (Zeno >= 85 占比映射)
    leaders = sum(1 for x in long_stocks if int(x.get("zeno_score", 0)) >= 85)
    lead_pct = leaders / total_stocks * 100.0
    leadership_score = int(max(5, min(98, round(lead_pct * 3.0))))

    composite = int(
        round(
            0.30 * trend_score
            + 0.25 * breadth_score
            + 0.15 * credit_score
            + 0.15 * vol_score
            + 0.15 * leadership_score
        )
    )

    sp_dist = _compute_distribution_days(spy_df) if spy_df is not None else {"count": 0, "window": 25, "dots": []}
    qq_dist = _compute_distribution_days(qqq_df) if qqq_df is not None else {"count": 0, "window": 25, "dots": []}

    if composite >= 65 and sp_dist["count"] <= 4 and qq_dist["count"] <= 4:
        light = "GREEN"
        label = "多头趋势确认"
        summary = "顺势做多领涨股，分批试错加仓"
        exposure = 80
        risk = 1.0
    elif composite >= 40:
        light = "AMBER"
        label = "震荡分化观察"
        summary = "精选高紧度强势股，轻仓控风险"
        exposure = 35
        risk = 0.5
    else:
        light = "RED"
        label = "市场调整中"
        summary = "防守为主，少开新仓，保护净值"
        exposure = 0
        risk = 0.0

    buy_n = sum(1 for x in scored_items if x.get("signal") == "BUY")
    trim_n = sum(1 for x in scored_items if x.get("signal") == "TRIM")
    sell_n = sum(1 for x in scored_items if x.get("signal") == "SELL")

    return {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "regime": {
            "light": light,
            "label": label,
            "summary": summary,
            "score": composite,
            "suggested_exposure_pct": exposure,
            "single_risk_pct": risk,
            "dimensions": {
                "trend": trend_score,
                "breadth": breadth_score,
                "credit": credit_score,
                "volatility": vol_score,
                "leadership": leadership_score,
            },
            "distribution_days": {
                "sp500": sp_dist,
                "nasdaq": qq_dist,
            },
        },
        "signal_counts": {
            "total": buy_n + trim_n + sell_n,
            "buy": buy_n,
            "trim": trim_n,
            "sell": sell_n,
        },
    }


def _quadrant_of(rs_ratio: float, rs_momentum: float) -> str:
    if rs_ratio >= 100.0 and rs_momentum >= 100.0:
        return "leading"
    if rs_ratio >= 100.0 and rs_momentum < 100.0:
        return "weakening"
    if rs_ratio < 100.0 and rs_momentum < 100.0:
        return "lagging"
    return "improving"


def _build_rrg_windows(
    group_members: Dict[str, List[Tuple[str, pd.Series]]],
    meta_map: Dict[str, Dict[str, Any]],
    spy_close: pd.Series,
) -> Dict[str, Any]:
    windows_cfg = {"1W": 5, "1M": 21, "3M": 63, "6M": 126}
    window_labels = {"1W": "1周", "1M": "1月", "3M": "3月", "6M": "6月"}
    windows_out: Dict[str, Any] = {}

    for w_key, lb in windows_cfg.items():
        rows: List[Dict[str, Any]] = []
        for sector, members in group_members.items():
            if not members:
                continue
            aligned = pd.concat(
                [s.reindex(spy_close.index).ffill() / s.dropna().iloc[0] for _, s in members],
                axis=1,
            )
            eq_idx = aligned.mean(axis=1).dropna()
            if len(eq_idx) < max(30, lb + 10):
                continue
            rel = (eq_idx / spy_close.reindex(eq_idx.index).ffill()).dropna()
            if len(rel) < 30:
                continue

            mean_long = rel.rolling(max(20, min(len(rel) - 1, lb * 2))).mean()
            std_long = rel.rolling(max(20, min(len(rel) - 1, lb * 2))).std().replace(0, np.nan)
            jdk_rs = (100.0 + ((rel - mean_long) / std_long) * 4.0).fillna(100.0)
            mom_base = jdk_rs.rolling(max(5, lb // 2)).mean()
            mom_std = jdk_rs.rolling(max(10, lb)).std().replace(0, np.nan)
            jdk_mom = (100.0 + ((jdk_rs - mom_base) / mom_std) * 4.0).fillna(100.0)

            trail_pts: List[Dict[str, Any]] = []
            step = max(1, lb // 5)
            indices = sorted({max(0, len(jdk_rs) - 1 - k * step) for k in range(6)})
            for ti in indices:
                trail_pts.append(
                    {
                        "date": jdk_rs.index[ti].strftime("%Y-%m-%d"),
                        "rs_ratio": _clean_float(jdk_rs.iloc[ti], 2, 100.0),
                        "rs_momentum": _clean_float(jdk_mom.iloc[ti], 2, 100.0),
                    }
                )

            cur_rs = float(trail_pts[-1]["rs_ratio"])
            cur_mom = float(trail_pts[-1]["rs_momentum"])
            quadrant = _quadrant_of(cur_rs, cur_mom)
            if len(trail_pts) >= 2:
                prev_rs = float(trail_pts[-2]["rs_ratio"])
                prev_mom = float(trail_pts[-2]["rs_momentum"])
                prev_quadrant = _quadrant_of(prev_rs, prev_mom)
                accelerating = bool(cur_mom > prev_mom and cur_rs >= prev_rs - 0.3)
            else:
                prev_quadrant = quadrant
                accelerating = False

            moved_to_leading = bool(quadrant == "leading" and prev_quadrant != "leading")
            dropped_from_leading = bool(quadrant != "leading" and prev_quadrant == "leading")

            base_idx = max(0, len(eq_idx) - 1 - lb)
            base_val = float(eq_idx.iloc[base_idx])
            ret_pct = ((float(eq_idx.iloc[-1]) / base_val) - 1.0) * 100.0 if base_val > 0 else 0.0

            member_metas = [meta_map[s] for s, _ in members if s in meta_map]
            members_sorted = sorted(
                member_metas,
                key=lambda x: (-int(x.get("zeno_score", 0)), -float(x.get("avg_dvol_20d", 0.0)), str(x.get("symbol", ""))),
            )
            zeno85_cnt = sum(1 for m in member_metas if int(m.get("zeno_score", 0)) >= 85)
            zeno85_ratio = (zeno85_cnt / max(1, len(member_metas))) * 100.0
            avg_chg_1d = (
                sum(float(m.get("chg_1d", 0.0)) for m in member_metas) / max(1, len(member_metas))
            )
            delta_score = _clean_float(cur_mom - 100.0, 2)
            top_stocks = sorted(
                member_metas,
                key=lambda x: (-int(x.get("zeno_score", 0)), -float(x.get("chg_1m", 0.0))),
            )[:3]

            rows.append(
                {
                    "sector": sector,
                    "rs_ratio": _clean_float(cur_rs, 2, 100.0),
                    "rs_momentum": _clean_float(cur_mom, 2, 100.0),
                    "quadrant": quadrant,
                    "prev_quadrant": prev_quadrant,
                    "moved_to_leading": moved_to_leading,
                    "dropped_from_leading": dropped_from_leading,
                    "accelerating": accelerating,
                    "ret_pct": _clean_float(ret_pct, 2),
                    "stock_count": len(members),
                    "zeno85_ratio": _clean_float(zeno85_ratio, 1),
                    "avg_change_pct": _clean_float(avg_chg_1d, 2),
                    "delta_score": delta_score,
                    "rank_change": delta_score,
                    "trail": trail_pts,
                    "top_stocks": [str(m.get("symbol", "")) for m in top_stocks],
                    "members": [str(m.get("symbol", "")) for m in members_sorted],
                    "leaders": [
                        {
                            "symbol": m.get("symbol"),
                            "zeno_score": m.get("zeno_score", 50),
                            "chg_1m": m.get("chg_1m", 0.0),
                        }
                        for m in top_stocks
                    ],
                }
            )

        rising = [x for x in sorted(rows, key=lambda x: x["delta_score"], reverse=True) if x["delta_score"] > 0][:5]
        falling = [x for x in sorted(rows, key=lambda x: x["delta_score"]) if x["delta_score"] < 0][:5]
        top_risers = [
            {
                "sector": x["sector"],
                "rs_ratio": x["rs_ratio"],
                "rs_momentum": x["rs_momentum"],
                "delta_score": x["delta_score"],
                "quadrant": x["quadrant"],
            }
            for x in rising
        ]
        top_fallers = [
            {
                "sector": x["sector"],
                "rs_ratio": x["rs_ratio"],
                "rs_momentum": x["rs_momentum"],
                "delta_score": x["delta_score"],
                "quadrant": x["quadrant"],
            }
            for x in falling
        ]
        leading_cnt = sum(1 for x in rows if x["quadrant"] == "leading")
        rising_cnt = sum(1 for x in rows if x["avg_change_pct"] > 0.0)
        improving_cnt = sum(1 for x in rows if x["rs_momentum"] >= 100.0)
        high_zeno_cnt = sum(1 for x in rows if x["zeno85_ratio"] >= 30.0)
        momentum_up_pct = _clean_float((improving_cnt / max(1, len(rows))) * 100.0, 1)

        windows_out[w_key] = {
            "key": w_key,
            "label": window_labels.get(w_key, w_key),
            "summary": {
                "sector_count": len(rows),
                "rising_pct": _clean_float((rising_cnt / max(1, len(rows))) * 100.0, 1),
                "leading_count": leading_cnt,
                "momentum_up_pct": momentum_up_pct,
                "improving_pct": momentum_up_pct,
                "high_zeno85_count": high_zeno_cnt,
            },
            "sectors": rows,
            "top_risers": top_risers,
            "top_fallers": top_fallers,
            "top_rising": rising,
            "top_falling": falling,
        }

    return windows_out


def compute_sector_rrg(
    symbol_dfs: Dict[str, pd.DataFrame],
    meta_map: Dict[str, Dict[str, Any]],
    spy_df: pd.DataFrame,
    subtrack_buckets: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    """按板块等权指数相对 SPY 计算经典 RRG 四象限轮动数据（自动剔除反向 ETF，可选输出细分赛道分组）。"""
    spy_norm = _normalize_ohlcv_df(spy_df)
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if len(spy_norm) < 40:
        return {
            "schema_version": "zenoview-rrg-v2",
            "generated_at_utc": now_utc,
            "benchmark": "SPY",
            "windows": {},
        }
    spy_close = spy_norm["close"]

    norm_closes: Dict[str, pd.Series] = {}
    sector_members: Dict[str, List[Tuple[str, pd.Series]]] = {}
    for sym, df in symbol_dfs.items():
        meta = meta_map.get(sym)
        if not meta or meta.get("asset_type") == "inverse_etf":
            continue
        if meta.get("asset_type") == "etf":
            continue
        ndf = _normalize_ohlcv_df(df)
        if len(ndf) < 40:
            continue
        norm_closes[sym] = ndf["close"]
        sector = str(meta.get("sector") or "其他")
        sector_members.setdefault(sector, []).append((sym, ndf["close"]))

    sector_windows = _build_rrg_windows(sector_members, meta_map, spy_close)

    groups: Dict[str, Any] = {
        "sectors": {
            "label": f"一级板块 ({len(sector_windows.get('1M', {}).get('sectors', [])) or 11})",
            "windows": sector_windows,
        }
    }

    if subtrack_buckets:
        subtrack_members: Dict[str, List[Tuple[str, pd.Series]]] = {}
        for track_name, track_syms in subtrack_buckets.items():
            members: List[Tuple[str, pd.Series]] = []
            for sym in track_syms:
                s_close = norm_closes.get(sym)
                if s_close is not None:
                    members.append((sym, s_close))
            if members:
                subtrack_members[track_name] = members
        if subtrack_members:
            subtrack_windows = _build_rrg_windows(subtrack_members, meta_map, spy_close)
            groups["subtracks"] = {
                "label": f"细分赛道 ({len(subtrack_windows.get('1M', {}).get('sectors', []))})",
                "windows": subtrack_windows,
            }

    return {
        "schema_version": "zenoview-rrg-v2",
        "generated_at_utc": now_utc,
        "benchmark": "SPY",
        "windows": sector_windows,
        "groups": groups,
    }


def _classify_us_intraday_session(dt: pd.Timestamp) -> str:
    """按美东时间段分类分时 K 线所属时段：PRE (04:00-09:30) / RTH (09:30-16:00) / POST (16:00-20:00)。"""
    mins = dt.hour * 60 + dt.minute
    if 240 <= mins < 570:
        return "PRE"
    if 570 <= mins < 960:
        return "RTH"
    if 960 <= mins < 1200:
        return "POST"
    return "OVERNIGHT"


def _despike_extended_hours_ohlc(norm: pd.DataFrame) -> pd.DataFrame:
    """
    清理美股盘前 (04:00-09:30 ET) 与盘后 (16:00-20:00 ET) 的单根 Form-T/暗盘毛刺针刺：
    仅当某根盘前/盘后 K 线的前后同日紧邻两根价格高度一致、而该根出现极端孤立插针时修正，绝不触碰常规盘 (RTH) 与真实新闻持续跳空。
    """
    n = len(norm)
    if n < 3:
        return norm

    opens = norm["open"].to_numpy(dtype=np.float64, copy=True)
    highs = norm["high"].to_numpy(dtype=np.float64, copy=True)
    lows = norm["low"].to_numpy(dtype=np.float64, copy=True)
    closes = norm["close"].to_numpy(dtype=np.float64, copy=True)
    mins = norm.index.hour * 60 + norm.index.minute
    dates = norm.index.date
    ranges = np.maximum(highs - lows, 0.0)

    for i in range(1, n - 1):
        m = int(mins[i])
        if 570 <= m < 960 or m < 240 or m >= 1200:
            continue
        if dates[i - 1] != dates[i] or dates[i + 1] != dates[i]:
            continue

        nb_mid = (closes[i - 1] + opens[i + 1]) / 2.0
        if nb_mid <= 0:
            continue
        if abs(closes[i - 1] - opens[i + 1]) / nb_mid > 0.008:
            continue

        nb_lo = min(lows[i - 1], lows[i + 1])
        nb_hi = max(highs[i - 1], highs[i + 1])

        local_ranges = [
            ranges[j]
            for j in range(max(0, i - 6), min(n, i + 7))
            if j != i and dates[j] == dates[i] and (int(mins[j]) < 570 or int(mins[j]) >= 960)
        ]
        med_rng = float(np.median(local_ranges)) if local_ranges else max(nb_mid * 0.003, 0.02)
        dev_thr = max(nb_mid * 0.008, med_rng * 4.0)

        if lows[i] < nb_lo - dev_thr:
            safe_lo = min(nb_lo, closes[i - 1], opens[i + 1])
            if opens[i] < nb_lo - dev_thr:
                opens[i] = closes[i - 1]
            if closes[i] < nb_lo - dev_thr:
                closes[i] = nb_mid
            lows[i] = min(opens[i], closes[i], safe_lo)
            highs[i] = max(highs[i], opens[i], closes[i])

        if highs[i] > nb_hi + dev_thr:
            safe_hi = max(nb_hi, closes[i - 1], opens[i + 1])
            if opens[i] > nb_hi + dev_thr:
                opens[i] = closes[i - 1]
            if closes[i] > nb_hi + dev_thr:
                closes[i] = nb_mid
            highs[i] = max(opens[i], closes[i], safe_hi)
            lows[i] = min(lows[i], opens[i], closes[i])

    out = norm.copy()
    out["open"] = opens
    out["high"] = highs
    out["low"] = lows
    out["close"] = closes
    return out


def _resample_intraday_eth(norm: pd.DataFrame, tf_norm: str) -> pd.DataFrame:
    """按美东全时段 (04:00–20:00 ET：盘前+常规盘+盘后) 对齐过滤与聚合分时 K 线。"""
    if len(norm) == 0:
        return norm
    mins = norm.index.hour * 60 + norm.index.minute
    eth = norm[(mins >= 240) & (mins < 1200)]
    work = _despike_extended_hours_ohlc(eth if len(eth) > 0 else norm)

    if tf_norm in ("1m", "5m", "65m"):
        return work

    if tf_norm == "15m":
        bucket_idx = [
            pd.Timestamp(dt.date()) + pd.Timedelta(minutes=((dt.hour * 60 + dt.minute) // 15) * 15)
            for dt in work.index
        ]
    elif tf_norm == "4h":
        bucket_idx = []
        for dt in work.index:
            m = dt.hour * 60 + dt.minute
            if m < 570:
                anchor = 240
            elif m < 810:
                anchor = 570
            elif m < 960:
                anchor = 810
            else:
                anchor = 960
            bucket_idx.append(pd.Timestamp(dt.date()) + pd.Timedelta(minutes=anchor))
    else:
        return work

    grouped = work.groupby(pd.DatetimeIndex(bucket_idx), sort=True).agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    return grouped.dropna(subset=["close"])


def _resample_intraday_rth(norm: pd.DataFrame, tf_norm: str) -> pd.DataFrame:
    """按美东常规交易时段 (09:30–16:00 ET) 对齐过滤与聚合分时 K 线。"""
    if len(norm) == 0:
        return norm
    mins = norm.index.hour * 60 + norm.index.minute
    rth = norm[(mins >= 570) & (mins < 960)]
    work = rth if len(rth) > 0 else norm

    if tf_norm in ("1m", "5m", "65m"):
        return work

    if tf_norm == "15m":
        bucket_idx = [
            pd.Timestamp(dt.date()) + pd.Timedelta(minutes=570 + ((max(570, dt.hour * 60 + dt.minute) - 570) // 15) * 15)
            for dt in work.index
        ]
    elif tf_norm == "4h":
        bucket_idx = [
            pd.Timestamp(dt.date()) + pd.Timedelta(minutes=570 if (dt.hour * 60 + dt.minute) < 810 else 810)
            for dt in work.index
        ]
    else:
        return work

    grouped = work.groupby(pd.DatetimeIndex(bucket_idx), sort=True).agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
    )
    return grouped.dropna(subset=["close"])


def _resample_daily_to_weekly(norm: pd.DataFrame) -> pd.DataFrame:
    """将日线/周线稳健聚合为周K（以每周最后一根真实交易日期为时间戳）。"""
    if len(norm) == 0:
        return norm
    iso = norm.index.isocalendar()
    week_keys = [f"{int(y)}-{int(w):02d}" for y, w in zip(iso.year, iso.week)]
    grouped = norm.copy()
    grouped["_wk"] = week_keys
    grouped["_dt"] = norm.index
    agg = grouped.groupby("_wk", sort=False).agg(
        {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
            "_dt": "last",
        }
    )
    agg.index = pd.DatetimeIndex(agg["_dt"])
    return agg[["open", "high", "low", "close", "volume"]].sort_index()


def _compute_ipo_short_window_checkup(
    idx: int,
    opens_arr: np.ndarray,
    highs_arr: np.ndarray,
    lows_arr: np.ndarray,
    closes_arr: np.ndarray,
    vols_arr: np.ndarray,
    dvols_arr: np.ndarray,
    ema10_arr: np.ndarray,
    ema20_arr: np.ndarray,
    atr_arr: np.ndarray,
) -> Dict[str, Any]:
    """
    次新股（上市 5~24 个交易日）纯因果短周期逐日体检：
    仅依赖 [:idx] 与 10/20 日均线、短周期量价基准、上市高低与 K 线形态，严格跳过 50/200 日线规则。
    """
    if idx <= 0:
        return {"good": [], "bad": [], "pocket_pivot": False}

    close = float(closes_arr[idx])
    open_v = float(opens_arr[idx])
    high = float(highs_arr[idx])
    low = float(lows_arr[idx])
    vol = float(vols_arr[idx])
    dvol = float(dvols_arr[idx])
    prev_close = float(closes_arr[idx - 1])
    prev_high = float(highs_arr[idx - 1])
    prev_low = float(lows_arr[idx - 1])

    bar_range = max(high - low, 1e-6)
    close_pos = (close - low) / bar_range
    ret_1d_pct = ((close / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0

    e10 = float(ema10_arr[idx])
    e20 = float(ema20_arr[idx])
    prev_e10 = float(ema10_arr[idx - 1])
    prev_e20 = float(ema20_arr[idx - 1])
    atr = float(atr_arr[idx]) if atr_arr[idx] > 0 else max(close * 0.02, 1e-6)
    prev_atr = float(atr_arr[idx - 1]) if atr_arr[idx - 1] > 0 else atr

    rvol_short = 1.0
    dvol_ratio_short = 1.0
    has_vol_baseline = False
    if idx >= 3:
        base_vols = vols_arr[max(1, idx - 10) : idx]
        base_dvols = dvols_arr[max(1, idx - 10) : idx]
        if len(base_vols) >= 2:
            has_vol_baseline = True
            mean_vol = float(np.mean(base_vols))
            mean_dvol = float(np.mean(base_dvols))
            rvol_short = (vol / mean_vol) if mean_vol > 0 else 1.0
            dvol_ratio_short = (dvol / mean_dvol) if mean_dvol > 0 else 1.0

    good: List[str] = []
    bad: List[str] = []

    # 1. 10/20 日均线事件（严格首次上穿/下破）
    if idx >= 3:
        if close > e10 and prev_close <= prev_e10:
            good.append("收盘重回 10 日线")
        elif close < e10 and prev_close >= prev_e10:
            bad.append("收盘跌破 10 日线")

    if idx >= 5:
        if close > e20 and prev_close <= prev_e20:
            good.append("站上 20 日线")
        elif close < e20 and prev_close >= prev_e20:
            bad.append("跌破 20 日线")

        if (close > e10 > e20) and not (prev_close > prev_e10 > prev_e20):
            good.append("短期均线多头排列 (10>20)")

        # 2. 上市以来新高 / 新低（仅看 [:idx]）
        prev_ipo_high = float(np.max(highs_arr[:idx]))
        prev_ipo_low = float(np.min(lows_arr[:idx]))
        if close > prev_ipo_high and prev_close <= prev_ipo_high:
            good.append("收盘创上市新高")
        if close < prev_ipo_low and prev_close >= prev_ipo_low:
            bad.append("收盘创上市新低")

    # 3. 短周期量价异动
    if idx >= 3 and has_vol_baseline:
        if max(rvol_short, dvol_ratio_short) >= 1.45 and close > prev_close and close >= open_v:
            good.append(f"放量上攻 ({rvol_short:.1f}x)")
        elif max(rvol_short, dvol_ratio_short) >= 1.45 and close < prev_close and close <= open_v:
            bad.append(f"放量下跌 ({rvol_short:.1f}x)")
        elif dvol_ratio_short <= 0.60 and close >= prev_close * 0.992 and close > e10:
            good.append("缩量地量企稳")

    # 4. Pocket Pivot 口袋支点
    pocket_pivot = False
    if idx >= 5 and close > prev_close and close >= e10 and vol > 0:
        win_start = max(1, idx - 10)
        down_mask = closes_arr[win_start:idx] < closes_arr[win_start - 1 : idx - 1]
        if np.any(down_mask):
            max_down_vol = float(np.max(vols_arr[win_start:idx][down_mask]))
            max_down_dvol = float(np.max(dvols_arr[win_start:idx][down_mask]))
            if vol > max_down_vol or (dvol >= 1.10 * max_down_dvol and dvol_ratio_short >= 1.15):
                pocket_pivot = True
                good.append("满足 Pocket Pivot 口袋支点")

    # 5. 单日强弱与 K 线形态
    if ret_1d_pct >= 4.0 and close_pos >= 0.70:
        good.append(f"单日强势拉升 (+{ret_1d_pct:.1f}%)")
    elif ret_1d_pct <= -4.0 and close_pos <= 0.30:
        bad.append(f"单日显著杀跌 ({ret_1d_pct:.1f}%)")

    if low > prev_high * 1.002 and close > prev_close:
        good.append("向上跳空未补")
    if high < prev_low * 0.998:
        bad.append("向下跳空未补")

    if low < prev_low and high > prev_high and close > prev_close and close > open_v:
        good.append("外包日强势反包")

    if idx >= 3 and has_vol_baseline:
        upper_wick = high - max(open_v, close)
        if rvol_short >= 1.35 and (upper_wick / bar_range) >= 0.55 and close_pos <= 0.35 and close > e10:
            bad.append("放量长上影滞涨")

    if idx >= 5:
        ext_atr = (close - e10) / atr if atr > 0 else 0.0
        prev_ext_atr = (prev_close - prev_e10) / prev_atr if prev_atr > 0 else 0.0
        if ext_atr >= 3.0 and prev_ext_atr < 3.0:
            bad.append(f"距 10EMA 乖离偏高 (+{ext_atr:.1f} ATR)")

    return {"good": good, "bad": bad, "pocket_pivot": pocket_pivot}


def build_chart_payload_v2(
    symbol: str,
    tf: str,
    df: pd.DataFrame,
    meta: Optional[Dict[str, Any]] = None,
    spy_close: Optional[pd.Series] = None,
    options_wall: Optional[Dict[str, Any]] = None,
    sr_ladder: Optional[Dict[str, Any]] = None,
    extended: bool = False,
) -> Dict[str, Any]:
    """
    构造 v2 看盘接口 /api/chart 响应：
    - tf == "1d"：返回全套均线、四色成交额、日线信号与逐日体检历史数组；
    - tf in ("1w", "1wk")：返回周线均线与四色成交额，严禁输出信号；
    - tf in ("1m", "5m", "15m", "65m", "4h")：严禁生成或输出信号与体检，强制设 signal_daily_only=True 并附日内关键位。
    """
    tf_norm = str(tf or "1d").strip().lower()
    if tf_norm == "1wk":
        tf_norm = "1w"
    sym_upper = str(symbol or "").strip().upper()
    meta = dict(meta or {})

    if tf_norm == "1d":
        ind = compute_daily_indicators(df, spy_close=spy_close, include_bars=True, symbol=sym_upper)
        if ind is not None:
            bars = ind["bars"]
            eff_sr = sr_ladder if sr_ladder is not None else ind.get("sr_ladder")
            return {
                "symbol": sym_upper,
                "tf": "1d",
                "signal_daily_only": False,
                "meta": {
                    "name": meta.get("name") or sym_upper,
                    "zeno_score": int(meta.get("zeno_score") or 50),
                    "health": ind.get("health", meta.get("health") or "WATCH"),
                    "stage": int(ind.get("stage", meta.get("stage") or 1)),
                    "adr_20": ind.get("adr_20", 0.0),
                    "rs_rating": int(meta.get("rs_rating") or 50),
                    "triple_green_days": int(ind.get("triple_green_days", 0)),
                },
                "options_wall": options_wall,
                "sr_ladder": eff_sr,
                "bars": bars,
            }

        # 次新股兜底（上市 1~24 个交易日）：照常输出已有的日 K / 均线 / 成交额与基础撑压，
        # 上市 >= 5 个交易日开启纯因果短周期逐日体检（跳过 50/200 日线规则），趋势买卖信号仍需满 25 日。
        norm_ipo = _normalize_ohlcv_df(df)
        ipo_bars: List[Dict[str, Any]] = []
        ipo_adr = 0.0
        eff_sr = sr_ladder
        ipo_days = int(len(norm_ipo))
        ipo_short_enabled = ipo_days >= 5
        if ipo_days > 0:
            c_s = norm_ipo["close"]
            o_s = norm_ipo["open"]
            h_s = norm_ipo["high"]
            l_s = norm_ipo["low"]
            v_s = norm_ipo["volume"]
            ema10_s = c_s.ewm(span=10, adjust=False).mean()
            ema20_s = c_s.ewm(span=20, adjust=False).mean()
            prev_c_s = c_s.shift(1).fillna(o_s)
            tr_s = pd.concat(
                [
                    (h_s - l_s).abs(),
                    (h_s - prev_c_s).abs(),
                    (l_s - prev_c_s).abs(),
                ],
                axis=1,
            ).max(axis=1)
            atr14_s = tr_s.rolling(14, min_periods=1).mean()
            dvol_s = c_s * v_s
            dvol_ma20_s = dvol_s.rolling(20, min_periods=1).mean()
            ipo_adr = _clean_float((((h_s - l_s) / c_s.replace(0, np.nan)).fillna(0.0) * 100.0).mean(), 2)
            eff_sr = sr_ladder if sr_ladder is not None else compute_sr_ladder(norm_ipo, symbol=sym_upper)

            opens_arr = o_s.to_numpy(dtype=np.float64)
            highs_arr = h_s.to_numpy(dtype=np.float64)
            lows_arr = l_s.to_numpy(dtype=np.float64)
            closes_arr = c_s.to_numpy(dtype=np.float64)
            vols_arr = v_s.to_numpy(dtype=np.float64)
            dvols_arr = dvol_s.to_numpy(dtype=np.float64)
            ema10_arr = ema10_s.to_numpy(dtype=np.float64)
            ema20_arr = ema20_s.to_numpy(dtype=np.float64)
            atr14_arr = atr14_s.to_numpy(dtype=np.float64)

            for idx in range(ipo_days):
                c_v = float(closes_arr[idx])
                o_v = float(opens_arr[idx])
                v_v = float(vols_arr[idx])
                dv_v = float(dvols_arr[idx])
                prv_c = float(closes_arr[idx - 1]) if idx > 0 else o_v
                vc, vt = _classify_volume_bar(c_v, o_v, prv_c, dv_v, float(dvol_ma20_s.iloc[idx]))
                if ipo_short_enabled:
                    chk_res = _compute_ipo_short_window_checkup(
                        idx=idx,
                        opens_arr=opens_arr,
                        highs_arr=highs_arr,
                        lows_arr=lows_arr,
                        closes_arr=closes_arr,
                        vols_arr=vols_arr,
                        dvols_arr=dvols_arr,
                        ema10_arr=ema10_arr,
                        ema20_arr=ema20_arr,
                        atr_arr=atr14_arr,
                    )
                    chk_payload = {"good": chk_res["good"], "bad": chk_res["bad"]}
                    is_pp = bool(chk_res["pocket_pivot"])
                else:
                    chk_payload = {"good": [], "bad": []}
                    is_pp = False
                ipo_bars.append(
                    {
                        "time": norm_ipo.index[idx].strftime("%Y-%m-%d"),
                        "open": _clean_float(o_v, 2),
                        "high": _clean_float(highs_arr[idx], 2),
                        "low": _clean_float(lows_arr[idx], 2),
                        "close": _clean_float(c_v, 2),
                        "volume": int(round(v_v)),
                        "dollar_vol": _clean_float(dv_v, 0),
                        "vol_color": vc,
                        "vol_tier": vt,
                        "ema10": _clean_float(ema10_arr[idx], 2),
                        "ema20": _clean_float(ema20_arr[idx], 2),
                        "signal": None,
                        "pocket_pivot": is_pp,
                        "checkup": chk_payload,
                    }
                )
        return {
            "symbol": sym_upper,
            "tf": "1d",
            "signal_daily_only": False,
            "ipo_limited": ipo_days > 0,
            "ipo_trading_days": ipo_days,
            "checkup_mode": "ipo_short" if ipo_short_enabled else "ipo_wait",
            "signal_notice": (
                f"次新股仅上市 {ipo_days} 个交易日，已开启短周期体检（跳过 50/200 日线），满 25 日开启趋势买卖信号"
                if ipo_short_enabled
                else (
                    f"次新股仅上市 {ipo_days} 个交易日，满 5 日开启短周期体检、满 25 日开启趋势买卖信号"
                    if ipo_days > 0
                    else ""
                )
            ),
            "meta": {
                "name": meta.get("name") or sym_upper,
                "zeno_score": int(meta.get("zeno_score") or 50),
                "health": meta.get("health") or "WATCH",
                "stage": int(meta.get("stage") or 1),
                "adr_20": ipo_adr,
                "rs_rating": int(meta.get("rs_rating") or 50),
                "triple_green_days": 0,
            },
            "options_wall": options_wall,
            "sr_ladder": eff_sr,
            "bars": ipo_bars,
        }

    if tf_norm == "1w":
        norm = _normalize_ohlcv_df(df)
        weekly_df = _resample_daily_to_weekly(norm)
        eff_sr = sr_ladder if sr_ladder is not None else compute_sr_ladder(norm, symbol=sym_upper)
        bars_weekly: List[Dict[str, Any]] = []
        if len(weekly_df) > 0:
            close_s = weekly_df["close"]
            open_s = weekly_df["open"]
            high_s = weekly_df["high"]
            low_s = weekly_df["low"]
            vol_s = weekly_df["volume"]
            ema10_s = close_s.ewm(span=10, adjust=False).mean()
            ema20_s = close_s.ewm(span=20, adjust=False).mean()
            ema50_s = close_s.ewm(span=50, adjust=False).mean()
            ema200_s = close_s.ewm(span=200, adjust=False).mean()
            dvol_s = close_s * vol_s
            dvol_ma20_s = dvol_s.rolling(20, min_periods=1).mean()

            start_idx = max(0, len(weekly_df) - 200)
            for idx in range(start_idx, len(weekly_df)):
                c_v = float(close_s.iloc[idx])
                o_v = float(open_s.iloc[idx])
                v_v = float(vol_s.iloc[idx])
                dv_v = c_v * v_v
                prv_c = float(close_s.iloc[idx - 1]) if idx > 0 else o_v
                vc, vt = _classify_volume_bar(c_v, o_v, prv_c, dv_v, float(dvol_ma20_s.iloc[idx]))
                bars_weekly.append(
                    {
                        "time": weekly_df.index[idx].strftime("%Y-%m-%d"),
                        "open": _clean_float(o_v, 2),
                        "high": _clean_float(high_s.iloc[idx], 2),
                        "low": _clean_float(low_s.iloc[idx], 2),
                        "close": _clean_float(c_v, 2),
                        "volume": int(round(v_v)),
                        "dollar_vol": _clean_float(dv_v, 0),
                        "vol_color": vc,
                        "vol_tier": vt,
                        "ema10": _clean_float(ema10_s.iloc[idx], 2),
                        "ema20": _clean_float(ema20_s.iloc[idx], 2),
                        "ema50": _clean_float(ema50_s.iloc[idx], 2),
                        "ema200": _clean_float(ema200_s.iloc[idx], 2),
                        "signal": None,
                        "pocket_pivot": False,
                        "checkup": {"good": [], "bad": []},
                    }
                )

        return {
            "symbol": sym_upper,
            "tf": "1w",
            "signal_daily_only": True,
            "signal_notice": "周线仅展示趋势与成交额，信号请切回日K",
            "signals": [],
            "daily_checkup": [],
            "meta": {
                "name": meta.get("name") or sym_upper,
                "zeno_score": int(meta.get("zeno_score") or 50),
                "health": meta.get("health") or "WATCH",
                "stage": int(meta.get("stage") or 1),
                "adr_20": _clean_float(meta.get("adr_20", 0.0), 2),
                "rs_rating": int(meta.get("rs_rating") or 50),
            },
            "options_wall": options_wall,
            "sr_ladder": eff_sr,
            "bars": bars_weekly,
        }

    # 分时图铁律（1m / 5m / 15m / 65m / 4h）：严禁输出日线信号、健康三线或体检结果
    norm = _normalize_ohlcv_df(df)
    aligned = _resample_intraday_eth(norm, tf_norm) if extended else _resample_intraday_rth(norm, tf_norm)
    sr_src = aligned if len(aligned) >= 5 else norm
    eff_sr = sr_ladder if sr_ladder is not None else compute_sr_ladder(sr_src, symbol=sym_upper, tf=tf_norm)
    bars_intraday: List[Dict[str, Any]] = []
    vwap_val: Optional[float] = None
    pdh_val: Optional[float] = None
    pdl_val: Optional[float] = None

    if len(aligned) > 0:
        max_bars = (480 if tf_norm == "1m" else 360) if extended else (300 if tf_norm == "1m" else 240)
        tail = aligned.iloc[-max_bars:]
        dates = pd.Series(tail.index.date, index=tail.index)
        last_day = dates.iloc[-1]
        today_df = tail[dates == last_day]
        prev_days_df = tail[dates < last_day]
        if len(prev_days_df) > 0:
            prev_dates = pd.Series(prev_days_df.index.date, index=prev_days_df.index)
            prev_day = prev_dates.iloc[-1]
            p_df = prev_days_df[prev_dates == prev_day]
            p_mins = p_df.index.hour * 60 + p_df.index.minute
            p_rth = p_df[(p_mins >= 570) & (p_mins < 960)]
            p_ref = p_rth if len(p_rth) > 0 else p_df
            pdh_val = _clean_float(p_ref["high"].max(), 2)
            pdl_val = _clean_float(p_ref["low"].min(), 2)
        if len(today_df) > 0:
            t_mins = today_df.index.hour * 60 + today_df.index.minute
            t_rth = today_df[(t_mins >= 570) & (t_mins < 960)]
            vwap_df = t_rth if len(t_rth) > 0 else today_df
            tp = (vwap_df["high"] + vwap_df["low"] + vwap_df["close"]) / 3.0
            v_sum = float(vwap_df["volume"].sum())
            if v_sum > 0:
                vwap_val = _clean_float((tp * vwap_df["volume"]).sum() / v_sum, 2)

        for dt, row in tail.iterrows():
            c_v = float(row["close"])
            v_v = float(row["volume"])
            bars_intraday.append(
                {
                    "time": dt.strftime("%Y-%m-%d %H:%M"),
                    "open": _clean_float(row["open"], 2),
                    "high": _clean_float(row["high"], 2),
                    "low": _clean_float(row["low"], 2),
                    "close": _clean_float(c_v, 2),
                    "volume": int(round(v_v)),
                    "dollar_vol": _clean_float(c_v * v_v, 0),
                    "vol_color": "NEUTRAL",
                    "session": _classify_us_intraday_session(dt),
                    "signal": None,
                    "pocket_pivot": False,
                    "checkup": {"good": [], "bad": []},
                }
            )

    return {
        "symbol": sym_upper,
        "tf": tf_norm,
        "extended_hours": bool(extended),
        "signal_daily_only": True,
        "signal_notice": "信号与逐日体检仅支持日线",
        "signals": [],
        "daily_checkup": [],
        "intraday_levels": {
            "vwap": vwap_val,
            "pdh": pdh_val,
            "pdl": pdl_val,
        },
        "meta": {
            "name": meta.get("name") or sym_upper,
            "zeno_score": int(meta.get("zeno_score") or 50),
            "health": meta.get("health") or "WATCH",
            "stage": int(meta.get("stage") or 1),
            "adr_20": _clean_float(meta.get("adr_20", 0.0), 2),
            "rs_rating": int(meta.get("rs_rating") or 50),
        },
        "options_wall": options_wall,
        "sr_ladder": eff_sr,
        "bars": bars_intraday,
    }
