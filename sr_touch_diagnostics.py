#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sr_touch_diagnostics.py - 纯只读支撑/阻力触碰意图诊断 + 猎杀缓冲区 (Sweep Zone) + CMF_6 净吸筹引擎

设计原则（严格只读诊断层）：
1. 零外部网络请求、零改动交易策略参数、零触碰生产账本；
2. 用近 6 根 5m K 线归一化 CMF_6 = sum(CLV * Vol) / sum(Vol) 替代裸 CLV*Vol：
   - 显式处理 High == Low -> CLV = 0.0；
   - 显式处理 sum(Vol) == 0 或无量纯指数 (KOSPI / ^HSI 等) -> 返回 None 自动隐藏；
3. 3X 杠杆 ETF 母指数联动严格区分正向 (+1: SOXL->SOXX, TQQQ->QQQ, UPRO->SPY)
   与反向 (-1: SOXS->SOXX, SQQQ->QQQ, SPXU->SPY) 镜像核验；
4. 盘后/夜盘报价强制标注「盘后/夜盘参考(薄盘)」，绝不误判为机构实锤破位。
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

BROAD_1X_ETFS = frozenset({"SPY", "QQQ", "DIA", "IWM", "VOO", "VTI", "TLT", "GLD"})
LEVERAGED_3X_ETFS = frozenset({"SOXL", "SOXS", "TQQQ", "SQQQ", "UPRO", "SPXU", "KORU"})
CRYPTO_24H_TICKERS = frozenset({"BTC-USD", "SKHYNIX", "SAMSUNG"})
ZERO_VOLUME_INDEX_TICKERS = frozenset({
    "KOSPI", "^HSI", "HSTECH", "^N225", "^TWII", "000688", "399006",
})

# 3X 杠杆 ETF -> (母指数, 方向符号 +1同向 / -1反向)
PARENT_INDEX_LINK_MAP: Dict[str, Tuple[str, int]] = {
    "SOXL": ("SOXX", 1),
    "SOXS": ("SOXX", -1),
    "TQQQ": ("QQQ", 1),
    "SQQQ": ("QQQ", -1),
    "UPRO": ("SPY", 1),
    "SPXU": ("SPY", -1),
    "KORU": ("KOSPI", 1),
}

TOUCH_META: Dict[str, Dict[str, str]] = {
    "SWEEP_RECLAIM": {
        "emoji": "⚡",
        "label": "⚡ 扫损放量收回",
        "short": "扫损放量收回",
        "tone": "bull",
    },
    "TRUE_ABSORPTION": {
        "emoji": "🔥",
        "label": "🔥 真买盘承接",
        "short": "真买盘承接",
        "tone": "bull",
    },
    "SHORT_COVERING": {
        "emoji": "🟡",
        "label": "🟡 疑似空头回补",
        "short": "疑似空头回补",
        "tone": "warn",
    },
    "BREAKDOWN_ACCEL": {
        "emoji": "🔴",
        "label": "🔴 放量破位加速",
        "short": "放量破位加速",
        "tone": "bear",
    },
    "RESISTANCE_REJECT": {
        "emoji": "🟠",
        "label": "🟠 阻力受阻派发",
        "short": "阻力受阻",
        "tone": "warn",
    },
    "RESISTANCE_BREAK": {
        "emoji": "🚀",
        "label": "🚀 放量冲破阻力",
        "short": "放量冲破",
        "tone": "bull",
    },
}


def _sf(val: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if val is None or val == "" or isinstance(val, bool):
            return default
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except Exception:
        return default


def compute_cmf_6(
    bars_5m: Iterable[Any],
    lookback: int = 6,
    ticker: str = "",
) -> Optional[float]:
    """
    计算近 `lookback` 根 (默认 6 根 = 30 分钟) 5m K 线归一化 Chaikin Money Flow (CMF_6, -100% ~ +100%):
      CLV = ((C - L) - (H - C)) / (H - L)
    防零除保护：
      - 无量纯指数 (KOSPI / ^HSI 等) 直接返回 None；
      - High == Low (一字十字星/停牌) 强制 CLV = 0.0；
      - sum(Vol) <= 0 直接返回 None（绝不除零、绝不输出假 0%）。
    每根 bar 支持 dict ({high/High, low/Low, close/Close, volume/Volume})
    或 list/tuple ([..., open, high, low, close, vol] / [high, low, close, vol])。
    """
    tk_u = str(ticker or "").strip().upper()
    if tk_u in ZERO_VOLUME_INDEX_TICKERS:
        return None

    rows = list(bars_5m or [])
    if not rows:
        return None
    tail = rows[-max(1, int(lookback)):]

    num = 0.0
    den = 0.0
    for b in tail:
        h = l = c = v = None
        if isinstance(b, dict):
            h = _sf(b.get("High") if "High" in b else b.get("high"))
            l = _sf(b.get("Low") if "Low" in b else b.get("low"))
            c = _sf(b.get("Close") if "Close" in b else b.get("close"))
            v = _sf(b.get("Volume") if "Volume" in b else b.get("volume"), 0.0)
        elif isinstance(b, (list, tuple)):
            if len(b) >= 6:
                # [time, open, high, low, close, vol]
                h, l, c, v = _sf(b[2]), _sf(b[3]), _sf(b[4]), _sf(b[5], 0.0)
            elif len(b) == 4:
                # [high, low, close, vol]
                h, l, c, v = _sf(b[0]), _sf(b[1]), _sf(b[2]), _sf(b[3], 0.0)
        if h is None or l is None or c is None or v is None or v <= 0.0:
            continue
        span = h - l
        if span <= 1e-12:
            clv = 0.0
        else:
            clv = max(-1.0, min(1.0, ((c - l) - (h - c)) / span))
        num += clv * v
        den += v

    if den <= 0.0:
        return None
    return round((num / den) * 100.0, 1)


def compute_atr_5m_pct(
    bars_5m: Iterable[Any],
    lookback: int = 14,
    ticker: str = "",
) -> Optional[float]:
    """
    计算近 `lookback` 根 (默认 14 根) 5m K 线归一化 ATR_5m (小数比例，如 0.0065 表示 0.65%)：
    - 无量纯指数 (KOSPI / ^HSI 等) 或样本不足 (<3根) 直接返回 None（回退固定档宽）。
    """
    tk_u = str(ticker or "").strip().upper()
    if tk_u in ZERO_VOLUME_INDEX_TICKERS:
        return None
    rows = list(bars_5m or [])
    if len(rows) < 3:
        return None
    tail = rows[-(max(3, int(lookback)) + 1):]
    parsed: List[Tuple[float, float, float]] = []
    for b in tail:
        h = l = c = None
        if isinstance(b, dict):
            h = _sf(b.get("High") if "High" in b else b.get("high"))
            l = _sf(b.get("Low") if "Low" in b else b.get("low"))
            c = _sf(b.get("Close") if "Close" in b else b.get("close"))
        elif isinstance(b, (list, tuple)):
            if len(b) >= 5:
                h, l, c = _sf(b[2]), _sf(b[3]), _sf(b[4])
            elif len(b) >= 3:
                h, l, c = _sf(b[0]), _sf(b[1]), _sf(b[2])
        if h is not None and l is not None and c is not None and h >= l and c > 0:
            parsed.append((h, l, c))
    if len(parsed) < 3:
        return None
    trs: List[float] = []
    for i in range(1, len(parsed)):
        h, l, _ = parsed[i]
        prev_c = parsed[i - 1][2]
        tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
        if math.isfinite(tr) and tr >= 0:
            trs.append(tr)
    if not trs:
        return None
    last_c = parsed[-1][2]
    if last_c <= 0:
        return None
    atr_val = sum(trs[-int(lookback):]) / len(trs[-int(lookback):])
    if atr_val <= 0:
        return None
    return round(atr_val / last_c, 6)


def _resolve_sweep_ext_pct(
    ticker: str = "",
    atr_5m_pct: Optional[float] = None,
    session_code: str = "REGULAR",
) -> Tuple[float, str]:
    """
    计算猎杀缓冲区向下延伸比例 (ext_pct, width_mode):
    - 常规盘 (REGULAR) 且有有效 5m ATR 且非无量纯指数：按 0.8 * ATR_5m 自适应伸缩并严格上下限钳位；
    - 盘前/盘后/夜盘薄盘或无量纯指数或缺失 5m ATR：安全回退固定档宽 (0.35% / 0.55% / 0.85%)。
    """
    tk_u = str(ticker or "").strip().upper()
    is_3x = tk_u in LEVERAGED_3X_ETFS
    is_broad = tk_u in BROAD_1X_ETFS
    is_zero_vol = tk_u in ZERO_VOLUME_INDEX_TICKERS

    if is_3x:
        fixed_pct, lo_cap, hi_cap = 0.0085, 0.0060, 0.0160
    elif is_broad:
        fixed_pct, lo_cap, hi_cap = 0.0035, 0.0025, 0.0065
    else:
        fixed_pct, lo_cap, hi_cap = 0.0055, 0.0035, 0.0110

    sess_u = str(session_code or "REGULAR").strip().upper()
    atr_f = _sf(atr_5m_pct)
    if sess_u == "REGULAR" and not is_zero_vol and atr_f is not None and atr_f > 0:
        # 兼容百分比传入 (如 0.85 -> 0.0085) 或小数传入 (0.0085)
        atr_dec = (atr_f / 100.0) if atr_f > 0.15 else atr_f
        clamped = max(lo_cap, min(hi_cap, 0.8 * atr_dec))
        return round(clamped, 6), "ATR5M"
    return fixed_pct, "FIXED"


def compute_sweep_zone(
    s1: Optional[float],
    ticker: str = "",
    atr_5m_pct: Optional[float] = None,
    session_code: str = "REGULAR",
) -> Optional[Tuple[float, float]]:
    """
    计算客观支撑锚点下方的流动性猎杀缓冲区 (Sweep Zone):
      - 常规盘支持 0.8 * ATR_5m 钳位自适应宽度；
      - 薄盘/无量指数回退固定档宽 (1X宽基 0.35% / 常规个股 0.55% / 3X杠杆 0.85%)。
    返回 (sweep_low, anchor_px) 或 None。
    """
    s1_f = _sf(s1)
    if s1_f is None or s1_f <= 0.0:
        return None
    ext_pct, _ = _resolve_sweep_ext_pct(ticker=ticker, atr_5m_pct=atr_5m_pct, session_code=session_code)
    return (round(s1_f * (1.0 - ext_pct), 2), round(s1_f, 2))


def select_active_sweep_anchor(
    price: Optional[float],
    s1: Optional[float] = None,
    s2: Optional[float] = None,
    pml: Optional[float] = None,
    orl: Optional[float] = None,
    pdl: Optional[float] = None,
    ticker: str = "",
    atr_5m_pct: Optional[float] = None,
    session_code: str = "REGULAR",
) -> Tuple[str, Optional[float], Optional[Tuple[float, float]], str]:
    """
    从客观关键支撑锚点池 {S1, S2, ORL, PML, PDL} 中实时自动切档（严禁随现价浮动！）：
    1. 若现价正刺入某个锚点的猎杀区内 (sw_lo <= price <= sw_hi) -> 优先锁定该活跃猎杀区；
    2. 否则挑选位于现价下方最近的一道未破支撑 (anchor <= price)，如跌破 S1 猎杀区后自动切档至 S2/PDL/PML/ORL；
    3. 若现价已跌破全部已知支撑 -> 显示最低一道防线（优先 S2），绝不把头顶失效的旧 S1 挂在界面上。
    返回 (anchor_key, anchor_px, (sw_lo, sw_hi), width_mode)。
    """
    px = _sf(price, 0.0) or 0.0
    sess_u = str(session_code or "REGULAR").strip().upper()
    ext_pct, width_mode = _resolve_sweep_ext_pct(ticker=ticker, atr_5m_pct=atr_5m_pct, session_code=sess_u)

    raw_cands: List[Tuple[str, Optional[float]]] = [("S1", s1), ("S2", s2), ("PDL", pdl)]
    if sess_u in ("PRE_MARKET", "REGULAR"):
        raw_cands.append(("PML", pml))
    if sess_u == "REGULAR":
        raw_cands.append(("ORL", orl))

    # 过滤有效正价锚点，并用优先级去重几乎重合的价位（0.1%内优先 S1/S2/ORL/PML/PDL）
    prio_rank = {"S1": 0, "ORL": 1, "PML": 2, "PDL": 3, "S2": 4}
    valid: List[Tuple[str, float, float, float]] = []
    for k, v in sorted(raw_cands, key=lambda kv: prio_rank.get(kv[0], 9)):
        vf = _sf(v)
        if vf is None or vf <= 0.0:
            continue
        if any(abs(vf - ex_v) / max(ex_v, 0.01) <= 0.0010 for _, ex_v, _, _ in valid):
            continue
        sw_lo = round(vf * (1.0 - ext_pct), 2)
        sw_hi = round(vf, 2)
        valid.append((k, round(vf, 2), sw_lo, sw_hi))

    if not valid:
        return "", None, None, width_mode

    if px <= 0.0:
        k0, v0, lo0, hi0 = valid[0]
        return k0, v0, (lo0, hi0), width_mode

    # 1) 现价正处于某客观锚点猎杀带内 -> 优先高亮该锚点（多重合取最高/最近）
    inside = [row for row in valid if row[2] <= px <= row[3]]
    if inside:
        inside.sort(key=lambda r: (-r[1], prio_rank.get(r[0], 9)))
        k, v, lo, hi = inside[0]
        return k, v, (lo, hi), width_mode

    # 2) 挑下方最近未破支撑（最大 anchor <= px）
    below = [row for row in valid if row[1] <= px]
    if below:
        below.sort(key=lambda r: (-r[1], prio_rank.get(r[0], 9)))
        k, v, lo, hi = below[0]
        return k, v, (lo, hi), width_mode

    # 3) 若现价已跌破全部已知支撑（例如极深破 S2），锁定最低一道防线而非头顶失效的 S1
    valid.sort(key=lambda r: (r[1], prio_rank.get(r[0], 9)))
    k, v, lo, hi = valid[0]
    return k, v, (lo, hi), width_mode


def diagnose_sr_touch(
    ticker: str,
    price: Optional[float],
    s1: Optional[float] = None,
    s2: Optional[float] = None,
    r1: Optional[float] = None,
    r2: Optional[float] = None,
    vwap: Optional[float] = None,
    rvol_5m: Optional[float] = None,
    is_5m_green: Optional[bool] = None,
    close_pos_5m: Optional[float] = None,
    ema9_5m: Optional[float] = None,
    min_low_3bars_5m: Optional[float] = None,
    cmf_6: Optional[float] = None,
    session_code: str = "REGULAR",
    ext_price: Optional[float] = None,
    spread_bps: Optional[float] = None,
    price_unit: str = "usd",
    pml: Optional[float] = None,
    orl: Optional[float] = None,
    pdl: Optional[float] = None,
    atr_5m_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """
    纯只读支撑/阻力触碰质量诊断：
    - 远离关键位时 touch_state = "IDLE"（前端隐藏胶囊保持界面极简清爽）；
    - 进入 S1/S2/ORL/PML/PDL 或 R1/R2 触碰带时输出明确意图诊断；
    - 猎杀区按客观锚点自动切档 (S1->S2/ORL/PML/PDL) 与常规盘 5m ATR 自适应宽度，绝不随现价浮动。
    """
    tk_u = str(ticker or "").strip().upper()
    is_3x = tk_u in LEVERAGED_3X_ETFS
    is_zero_vol_idx = tk_u in ZERO_VOLUME_INDEX_TICKERS
    is_pts = (str(price_unit or "usd").lower() == "pts") or (tk_u == "KOSPI")

    px = _sf(price, 0.0) or 0.0
    s1_f = _sf(s1, 0.0) or 0.0
    s2_f = _sf(s2, 0.0) or 0.0
    r1_f = _sf(r1, 0.0) or 0.0
    r2_f = _sf(r2, 0.0) or 0.0
    pml_f = _sf(pml, 0.0) or 0.0
    orl_f = _sf(orl, 0.0) or 0.0
    pdl_f = _sf(pdl, 0.0) or 0.0
    vwap_f = _sf(vwap)
    rvol_f = _sf(rvol_5m)
    ema9_f = _sf(ema9_5m)
    min_low_3 = _sf(min_low_3bars_5m)
    cpos = _sf(close_pos_5m)
    cmf_val = None if is_zero_vol_idx else _sf(cmf_6)

    sweep_anchor_key, sweep_anchor_px, sweep_pair, sweep_width_mode = select_active_sweep_anchor(
        price=px,
        s1=s1_f if s1_f > 0 else None,
        s2=s2_f if s2_f > 0 else None,
        pml=pml_f if pml_f > 0 else None,
        orl=orl_f if orl_f > 0 else None,
        pdl=pdl_f if pdl_f > 0 else None,
        ticker=tk_u,
        atr_5m_pct=atr_5m_pct,
        session_code=session_code,
    )
    sweep_lo = sweep_pair[0] if sweep_pair else None
    sweep_hi = sweep_pair[1] if sweep_pair else None
    in_sweep_zone = bool(sweep_lo is not None and sweep_hi is not None and px > 0 and sweep_lo <= px <= sweep_hi)

    near_band_pct = 0.012 if is_3x else 0.0065
    touch_state = "IDLE"
    near_level_key = ""
    near_level_px = 0.0

    # 选择当前最活跃的支撑位 (S1/S2 + 常规盘 V58 微结构位 ORL/PML/PDL) 与阻力位 (R1/R2)
    sess_u_chk = str(session_code or "REGULAR").strip().upper()
    sup_raw_pairs: List[Tuple[str, float]] = [("S1", s1_f), ("S2", s2_f)]
    if sess_u_chk == "REGULAR":
        sup_raw_pairs.extend([("ORL", orl_f), ("PML", pml_f), ("PDL", pdl_f)])
    sup_candidates = [(k, v) for k, v in sup_raw_pairs if v > 0]
    res_candidates = [(k, v) for k, v in (("R1", r1_f), ("R2", r2_f)) if v > 0]

    active_sup: Optional[Tuple[str, float]] = None
    best_sup_dist = 1e9
    for k, v in sup_candidates:
        if px > 0:
            d = abs(px - v) / v
            if d <= (near_band_pct * 1.4) and d < best_sup_dist:
                best_sup_dist = d
                active_sup = (k, v)

    active_res: Optional[Tuple[str, float]] = None
    for k, v in res_candidates:
        if px > 0 and abs(px - v) / v <= (near_band_pct * 1.2):
            active_res = (k, v)
            break

    # 1. 支撑位触碰诊断（优先判定扫损收回 / 放量破位 / 真买盘承接 / 疑似空头回补）
    if active_sup and px > 0:
        sk, sv = active_sup
        rel_s = (px - sv) / sv
        sweep_ext, _ = _resolve_sweep_ext_pct(ticker=tk_u, atr_5m_pct=atr_5m_pct, session_code=session_code)
        sv_sweep_lo = sv * (1.0 - sweep_ext)

        # (a) ⚡ 扫损放量收回：近3根5m低点刺穿支撑进入猎杀区，现价重新收回支撑上方且带量或正向吸筹
        dipped_below = (min_low_3 is not None and min_low_3 < sv and min_low_3 >= sv_sweep_lo * 0.992)
        reclaimed = px >= sv
        has_buy_confirm = (
            (rvol_f is not None and rvol_f >= 1.15)
            or (cmf_val is not None and cmf_val >= 15.0)
        )
        if dipped_below and reclaimed and has_buy_confirm and (is_5m_green is not False):
            touch_state = "SWEEP_RECLAIM"
            near_level_key, near_level_px = sk, sv

        # (b) 🔴 放量破位加速：价格有效跌穿支撑下方，且量能放大 / 净流出
        elif rel_s <= (-0.0020 if is_3x else -0.0010) and (
            (rvol_f is not None and rvol_f >= 1.20)
            and (cmf_val is None or cmf_val <= -10.0)
            and (is_5m_green is False or (cpos is not None and cpos <= 0.45))
        ):
            touch_state = "BREAKDOWN_ACCEL"
            near_level_key, near_level_px = sk, sv

        # (c) 贴近支撑带内 (±near_band_pct)：区分 真买盘承接 vs 疑似空头回补
        elif abs(rel_s) <= near_band_pct:
            upper_half = (cpos is None) or (cpos >= 0.55)
            strong_vol = (rvol_f is not None and rvol_f >= 1.20)
            strong_cmf = (cmf_val is None) or (cmf_val >= 15.0)
            above_anchor = px >= sv and (vwap_f is None or px >= vwap_f * 0.998)

            if strong_vol and (is_5m_green is True) and upper_half and strong_cmf and above_anchor:
                touch_state = "TRUE_ABSORPTION"
                near_level_key, near_level_px = sk, sv
            elif (
                (rvol_f is not None and rvol_f < 1.10)
                and (
                    (ema9_f is not None and px < ema9_f)
                    or (vwap_f is not None and px < vwap_f)
                    or (cmf_val is not None and cmf_val < 10.0)
                )
            ):
                touch_state = "SHORT_COVERING"
                near_level_key, near_level_px = sk, sv

    # 2. 阻力位触碰诊断（若支撑位未触发）
    if touch_state == "IDLE" and active_res and px > 0:
        rk, rv = active_res
        rel_r = (px - rv) / rv
        if rel_r >= (0.0020 if is_3x else 0.0010) and (rvol_f is not None and rvol_f >= 1.20) and (cmf_val is None or cmf_val >= 15.0):
            touch_state = "RESISTANCE_BREAK"
            near_level_key, near_level_px = rk, rv
        elif abs(rel_r) <= near_band_pct and (
            (cmf_val is not None and cmf_val <= -15.0)
            or ((is_5m_green is False) and (rvol_f is not None and rvol_f >= 1.15))
        ):
            touch_state = "RESISTANCE_REJECT"
            near_level_key, near_level_px = rk, rv

    meta = TOUCH_META.get(touch_state) or {}

    # 3. 盘后/夜盘薄盘参考校验（严禁把薄盘波动当成机构实锤破位）
    sess_u = str(session_code or "REGULAR").strip().upper()
    after_hours_note = ""
    if sess_u in ("PRE_MARKET", "POST_MARKET", "AFTER_HOURS", "OVERNIGHT", "OVERNIGHT_23X5", "MAINTENANCE_PAUSE") and tk_u not in CRYPTO_24H_TICKERS and not is_pts:
        ext_px_f = _sf(ext_price)
        sp_f = _sf(spread_bps)
        if ext_px_f and ext_px_f > 0 and s1_f > 0:
            diff_s1 = (ext_px_f - s1_f) / s1_f * 100.0
            if abs(diff_s1) <= (3.0 if is_3x else 1.5):
                sess_cn = (
                    "盘前" if sess_u == "PRE_MARKET"
                    else ("盘后" if sess_u in ("POST_MARKET", "AFTER_HOURS")
                          else ("维护停盘" if sess_u == "MAINTENANCE_PAUSE" else "夜盘"))
                )
                status_cn = f"站稳S1 ({diff_s1:+.1f}%)" if ext_px_f >= s1_f else f"暂破S1 ({diff_s1:+.1f}%)"
                sp_tag = ""
                if sp_f is not None and sp_f >= 0:
                    sp_tag = f", 点差 {sp_f:.0f}bps" + ("·偏宽" if sp_f > 25.0 else "")
                after_hours_note = f"{sess_cn}参考(薄盘): {status_cn}{sp_tag}"

    return {
        "ticker": tk_u,
        "touch_state": touch_state,
        "touch_label": meta.get("label", ""),
        "touch_short": meta.get("short", ""),
        "touch_tone": meta.get("tone", ""),
        "near_level_key": near_level_key,
        "near_level_px": round(near_level_px, 2) if near_level_px > 0 else None,
        "sweep_anchor_key": sweep_anchor_key,
        "sweep_anchor_px": sweep_anchor_px,
        "sweep_zone_low": sweep_lo,
        "sweep_zone_high": sweep_hi,
        "sweep_width_mode": sweep_width_mode,
        "in_sweep_zone": in_sweep_zone,
        "cmf_6": cmf_val,
        "parent_sync_ok": None,
        "parent_sync_text": "",
        "after_hours_note": after_hours_note,
        "is_zero_vol_index": is_zero_vol_idx,
    }


def enrich_parent_index_sync(diag_map: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """
    为 3X 杠杆 ETF 注入母指数联动核验（严格区分正向 +1 与反向 -1 镜像）：
    - 正向 (SOXL->SOXX, TQQQ->QQQ, UPRO->SPY, KORU->KOSPI)：
        3X 出现承接/扫损收回 -> 核验母指数是否同步偏强 (cmf_6 >= 5 或承接/突破)；
        3X 出现放量破位 -> 核验母指数是否同步偏弱 (cmf_6 <= -5 或破位/受阻)。
    - 反向 (SOXS->SOXX, SQQQ->QQQ, SPXU->SPY)：
        3X 出现承接/扫损收回 -> 核验母指数是否同步偏弱 (cmf_6 <= -5 或破位/受阻)；
        3X 出现放量破位 -> 核验母指数是否同步偏强 (cmf_6 >= 5 或承接/突破)。
    """
    if not isinstance(diag_map, dict):
        return diag_map

    bull_states = {"SWEEP_RECLAIM", "TRUE_ABSORPTION", "RESISTANCE_BREAK"}
    bear_states = {"BREAKDOWN_ACCEL", "RESISTANCE_REJECT"}

    for tk, (parent_tk, sign) in PARENT_INDEX_LINK_MAP.items():
        d = diag_map.get(tk)
        p = diag_map.get(parent_tk)
        if not isinstance(d, dict) or not isinstance(p, dict):
            continue
        st = str(d.get("touch_state") or "IDLE")
        p_st = str(p.get("touch_state") or "IDLE")
        p_cmf = _sf(p.get("cmf_6"))

        # 当 3X 处于活跃触发态，或者本身有有效 CMF_6 时均可给出母指数联动核验
        want_dir = 0
        if st in bull_states:
            want_dir = 1
        elif st in bear_states:
            want_dir = -1
        else:
            d_cmf = _sf(d.get("cmf_6"))
            if d_cmf is not None and abs(d_cmf) >= 20.0:
                want_dir = 1 if d_cmf > 0 else -1

        if want_dir == 0:
            continue

        expected_parent_dir = want_dir * sign  # +1 期望母指数走强，-1 期望母指数走弱
        if expected_parent_dir > 0:
            parent_agrees = (p_st in bull_states) or (p_cmf is not None and p_cmf >= 5.0)
            if parent_agrees:
                d["parent_sync_ok"] = True
                d["parent_sync_text"] = f"母指数 {parent_tk} 同步承接 ✅"
            else:
                d["parent_sync_ok"] = False
                d["parent_sync_text"] = f"母指数 {parent_tk} 未同步 ⚠️"
        else:
            parent_agrees = (p_st in bear_states) or (p_cmf is not None and p_cmf <= -5.0)
            if parent_agrees:
                d["parent_sync_ok"] = True
                d["parent_sync_text"] = f"母指数 {parent_tk} 同步走弱 ✅"
            else:
                d["parent_sync_ok"] = False
                d["parent_sync_text"] = f"母指数 {parent_tk} 未同步走弱 ⚠️"

    return diag_map
