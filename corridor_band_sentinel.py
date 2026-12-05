#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
corridor_band_sentinel.py - QQQ & SOXX 蓝色波动带 (P25~P75) 四向穿越 Discord 哨兵机器人

实时监测 QQQ 与 SOXX 在当日盘中预测「正常波动带 (P25~P75)」的四类边缘穿越事件：
  1. 突破上沿 (INSIDE/BELOW -> ABOVE): 上破 P75 上沿
  2. 砸破上沿 (ABOVE -> INSIDE):        从 P75 上方跌回蓝带以内
  3. 砸破下沿 (INSIDE/ABOVE -> BELOW): 下破 P25 下沿
  4. 突破下沿 (BELOW -> INSIDE):        从 P25 下方收回蓝带以内

支持：
  - 挂载在 integrated_market_radar.py 每 60s 主循环内自动推送（零额外行情请求）
  - 也可独立 CLI 运行: python corridor_band_sentinel.py --once / --daemon / --dry-run
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

_DISPATCH_LOCK = threading.Lock()
_FAST_THREAD_LOCK = threading.Lock()
_FAST_THREAD_STARTED = False
BINANCE_PERP_FAST_MAP: Dict[str, str] = {
    "SKHYNIX": "SKHYNIXUSDT",
    "SAMSUNG": "SAMSUNGUSDT",
}

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
    KST_TZ = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    ET_TZ = timezone(timedelta(hours=-5))
    KST_TZ = timezone(timedelta(hours=9))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FORECAST_PATH = os.path.join(BASE_DIR, "data_cache", "intraday_path_forecasts.json")
DEFAULT_SNAPSHOT_PATH = os.path.join(BASE_DIR, "data_cache", "latest_radar_snapshot.json")
DEFAULT_SR_ANCHORS_PATH = os.path.join(BASE_DIR, "data_cache", "daily_sr_anchors.json")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "data_cache", "corridor_band_state.json")

BAND_WATCH_TICKERS: Tuple[str, ...] = (
    "SPY", "QQQ", "SOXX", "SMH", "SOXL", "SOXS", "TQQQ", "SQQQ",
    "KOSPI", "SKHYNIX", "SAMSUNG",
    "XAUUSD", "BTC-USD",
)
SR_CORE_STOCK_TICKERS: Tuple[str, ...] = ()
SR_WATCH_TICKERS: Tuple[str, ...] = BAND_WATCH_TICKERS + SR_CORE_STOCK_TICKERS
LEVERAGED_3X_TICKERS = frozenset({"TQQQ", "SQQQ", "SOXL", "SOXS", "UPRO", "SPXU"})
INVERSE_3X_TICKERS = frozenset({"SQQQ", "SOXS", "SPXU"})
KRX_INDEX_TICKERS = frozenset({"KOSPI", "SKHYNIX", "SAMSUNG"})
CONTINUOUS_24H_TICKERS = frozenset({"XAUUSD", "BTC-USD"})
EXT_SR_WATCH_TICKERS = frozenset({"SPY", "QQQ", "SOXX", "SOXL", "SOXS", "TQQQ", "SQQQ"})
EXT_MAX_SPREAD_BPS: float = 25.0          # 盘前/盘后点差超过 25 bps 视为流动性枯竭，静默跳过
EXT_CONFIRM_POLLS: int = 3                # 盘前/盘后连续 3 次轮询确认突破/砸破（防薄盘插针）
EXT_STRONG_BREAK_MULT: float = 1.5        # 盘前/盘后单次强突破门槛放大 1.5 倍
POINTS_UNIT_TICKERS = frozenset({"KOSPI"})
BAND_HYSTERESIS_PCT: float = 0.0005  # 1X 标的 0.05% 回归滞回防贴线抖动
BAND_3X_HYSTERESIS_PCT: float = 0.0015  # 3X 杠杆 0.15% 回归滞回防贴线洗盘
BAND_24H_HYSTERESIS_MAP: Dict[str, float] = {
    "XAUUSD": 0.0010,   # 伦敦金 0.10% 滞回防贴线抖动
    "BTC-USD": 0.0030,  # 比特币 0.30% 滞回防 24H 插针刷屏
}
BAND_EVENT_COOLDOWN_SEC: float = 180.0  # 1X 同方向穿越冷却 3 分钟
BAND_3X_COOLDOWN_SEC: float = 300.0  # 3X 杠杆同方向穿越冷却 5 分钟防刷屏
BAND_24H_COOLDOWN_MAP: Dict[str, float] = {
    "XAUUSD": 900.0,    # 伦敦金同方向蓝带穿越冷却 15 分钟
    "BTC-USD": 1200.0,  # 比特币同方向蓝带穿越冷却 20 分钟
}

# 支撑带 / 阻力位监控参数（与 V2.0 筹码点位 daily_sr_anchors.json 对齐）
SR_NEAR_PCT_MAP: Dict[str, float] = {
    "SPY": 0.0030,     # 宽基 0.30% 内视为接近支撑/阻力
    "QQQ": 0.0035,     # 0.35% 内视为接近支撑/阻力
    "SOXX": 0.0050,    # 0.50% 内视为接近支撑/阻力（半导体波动率更高）
    "SMH": 0.0050,
    "KOSPI": 0.0040,   # 0.40% 内视为接近韩综支撑/阻力（约 21 pt）
    "SKHYNIX": 0.0050, # 0.50% 内视为接近币安海力士支撑/阻力
    "SAMSUNG": 0.0050, # 0.50% 内视为接近币安三星支撑/阻力
    "XAUUSD": 0.0035,  # 0.35% 内视为接近伦敦金支撑/阻力
    "BTC-USD": 0.0080, # 0.80% 内视为接近比特币支撑/阻力
    "TQQQ": 0.0080,    # 3X 杠杆 0.80% 内视为接近支撑/阻力
    "SQQQ": 0.0080,
    "SOXL": 0.0080,
    "SOXS": 0.0080,
    "UPRO": 0.0080,
    "SPXU": 0.0080,
}
SR_STRONG_BREAK_PCT_MAP: Dict[str, float] = {
    "SPY": 0.0020,
    "QQQ": 0.0025,     # 1X 单次强突破/砸破确认阈值 0.25%
    "SOXX": 0.0035,    # 1X 半导体单次强突破/砸破确认阈值 0.35%
    "SMH": 0.0035,
    "KOSPI": 0.0030,   # 1X 韩综单次强突破/砸破确认阈值 0.30%
    "SKHYNIX": 0.0040, # 币安海力士单次强突破/砸破确认阈值 0.40%
    "SAMSUNG": 0.0040, # 币安三星单次强突破/砸破确认阈值 0.40%
    "XAUUSD": 0.0025,  # 伦敦金单次强突破/砸破确认阈值 0.25%
    "BTC-USD": 0.0060, # 比特币单次强突破/砸破确认阈值 0.60%
    "TQQQ": 0.0060,    # 3X 杠杆单次强突破/砸破确认阈值 0.60%
    "SQQQ": 0.0060,
    "SOXL": 0.0060,
    "SOXS": 0.0060,
    "UPRO": 0.0060,
    "SPXU": 0.0060,
}
SR_CONFIRM_MARGIN_PCT: float = 0.0005      # 1X 连续 2 次轮询站稳/跌破最小有效幅度 0.05%
SR_3X_CONFIRM_MARGIN_PCT: float = 0.0015   # 3X 连续 2 次轮询站稳/跌破最小有效幅度 0.15%
SR_CONFIRM_POLLS: int = 2                  # 连续 2 次轮询确认突破/砸破（防 1 根毛刺假动作）
SR_NEAR_REARM_MULT: float = 1.6            # 离开 1.6 倍接近阈值后才重新武装「接近」提醒
SR_EVENT_COOLDOWN_SEC: float = 3600.0      # 60 分钟同标的同点位同状态防刷屏冷却锁
SR_3X_EVENT_COOLDOWN_SEC: float = 3600.0   # 3X 同样锁定 60 分钟防刷屏冷却

SR_EVENT_META: Dict[str, Dict[str, Any]] = {
    "SWEEP_RECLAIM": {
        "emoji": "⚡",
        "label": "扫损放量收回",
        "color": 0x10B981,
        "advice": "盘中下影线刺穿猎杀缓冲区后放量收回支撑上方，关注右侧流动性扫损承接。",
    },
    "NEAR_SUPPORT": {
        "emoji": "🟡",
        "label": "接近支撑带",
        "color": 0xFBBF24,
        "advice": "现价已贴近关键支撑带，重点观察承接与日内 VWAP/量能反应（企稳可看低吸，放量失守则严控止损）。",
    },
    "NEAR_RESISTANCE": {
        "emoji": "🟠",
        "label": "接近阻力位",
        "color": 0xFB923C,
        "advice": "现价已逼近上方关键阻力位，多单留意逢高分批止盈或移动保护，勿在阻力脸前盲目追高。",
    },
    "CONFIRMED_BREAK_RESISTANCE": {
        "emoji": "🚀",
        "label": "确认冲破阻力位",
        "color": 0x00E676,
        "advice": "价格连续站稳或放量冲破上方阻力，原阻力有望转化为支撑，顺势关注上行延续（回踩不破为佳）。",
    },
    "CONFIRMED_BREAK_SUPPORT": {
        "emoji": "💥",
        "label": "确认砸破支撑带",
        "color": 0xF85149,
        "advice": "价格连续失守或放量砸穿关键支撑带，警惕加速下探至下一档支撑，多单严格防守勿盲目接飞刀。",
    },
}

EVENT_META: Dict[str, Dict[str, Any]] = {
    "BREAK_ABOVE_UPPER": {
        "emoji": "🚀",
        "label": "突破蓝色波动带上沿",
        "color": 0x00E676,
        "advice": "多头动能冲出历史相似日 P75 上沿，关注顺势强势延续（勿轻易逆势摸顶）。",
    },
    "FALL_BELOW_UPPER": {
        "emoji": "⚠️",
        "label": "砸破蓝色波动带上沿",
        "color": 0xF59E0B,
        "advice": "现价从 P75 上沿跌回波动带以内，警惕假突破冲高回落、多单注意移动止盈。",
    },
    "BREAK_BELOW_LOWER": {
        "emoji": "🔴",
        "label": "砸破蓝色波动带下沿",
        "color": 0xF85149,
        "advice": "现价跌穿历史相似日 P25 下沿，警惕趋势性加速下探（多头防守 / 观察反向杠杆）。",
    },
    "RECLAIM_ABOVE_LOWER": {
        "emoji": "🟢",
        "label": "突破蓝色波动带下沿",
        "color": 0x38BDF8,
        "advice": "现价从 P25 下沿下方重新收回波动带以内，短线抛压暂缓（空单注意止盈保护）。",
    },
}


def _load_env_file(env_path: Optional[str] = None) -> None:
    path = env_path or os.path.join(BASE_DIR, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


_load_env_file()


DEFAULT_CHATROOM_CHANNEL_ID = "1569503977027014749"  # 群里 #聊天室


def get_band_webhook_url() -> str:
    """仅当显式配置了专属波动带 Webhook 时才优先走 Webhook；否则优先用机器人直发 #聊天室。"""
    return (
        os.environ.get("DISCORD_CORRIDOR_BAND_WEBHOOK_URL", "").strip()
        or os.environ.get("DISCORD_CORRIDOR_WEBHOOK_URL", "").strip()
    )


def get_band_bot_target() -> Tuple[str, str]:
    """返回 (bot_token, channel_id)，默认直发群里 #聊天室 (1569503977027014749)。"""
    tok = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    ch_id = (
        os.environ.get("DISCORD_CORRIDOR_BAND_CHANNEL_ID", "").strip()
        or DEFAULT_CHATROOM_CHANNEL_ID
    )
    return tok, ch_id


def get_fallback_claw_webhook_url() -> str:
    return os.environ.get("DISCORD_CLAW_WEBHOOK_URL", "").strip()


def _external_alerts_disabled() -> bool:
    val = str(os.environ.get("RADAR_DISABLE_EXTERNAL_ALERTS", "")).strip().lower()
    return val in ("1", "true", "yes", "on") or ("--no-alerts" in sys.argv)


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if val is None or val == "":
            return default
        fv = float(val)
        return fv if math.isfinite(fv) else default
    except Exception:
        return default


def _load_json(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except Exception:
        return {}


def _save_json_atomic(path: str, data: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def classify_band_zone(price: float, p25: float, p75: float) -> str:
    if price > p75:
        return "ABOVE"
    if price < p25:
        return "BELOW"
    return "INSIDE"


def evaluate_band_transition(
    prev_zone: Optional[str],
    price: float,
    p25: float,
    p75: float,
    hyst_pct: float = BAND_HYSTERESIS_PCT,
) -> Tuple[str, Optional[str]]:
    """
    根据上一状态与当前价格相对 P25/P75 位置，返回 (new_zone, event_code)。
    进入带外直接用精确 P75/P25；从带外回到带内叠加极小滞回 (0.05%) 防止贴线高频抖动。
    """
    if p25 <= 0 or p75 <= 0 or p75 < p25 or price <= 0:
        return (prev_zone or "INSIDE"), None

    if prev_zone is None:
        return classify_band_zone(price, p25, p75), None

    if prev_zone == "INSIDE":
        if price > p75:
            return "ABOVE", "BREAK_ABOVE_UPPER"
        if price < p25:
            return "BELOW", "BREAK_BELOW_LOWER"
        return "INSIDE", None

    if prev_zone == "ABOVE":
        if price < p25:
            return "BELOW", "BREAK_BELOW_LOWER"
        if price < p75 * (1.0 - hyst_pct):
            return "INSIDE", "FALL_BELOW_UPPER"
        return "ABOVE", None

    # prev_zone == "BELOW"
    if price > p75:
        return "ABOVE", "BREAK_ABOVE_UPPER"
    if price > p25 * (1.0 + hyst_pct):
        return "INSIDE", "RECLAIM_ABOVE_LOWER"
    return "BELOW", None


def _extract_quote_price_pct(symbol: str, quote_lookup: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    tk_u = str(symbol or "").strip().upper()
    q = quote_lookup.get(tk_u) or quote_lookup.get(symbol)
    if not isinstance(q, dict):
        return None, None
    px = None
    pct = None
    for k in ("active_price", "last", "ext_price", "price"):
        v = _safe_float(q.get(k))
        if v is not None and v > 0:
            px = v
            break
    if tk_u in KRX_INDEX_TICKERS or tk_u in CONTINUOUS_24H_TICKERS:
        pct_keys = ("pct_change", "change_pct", "effective_pct", "ext_pct")
    else:
        pct_keys = ("effective_pct", "pct_change", "change_pct", "ext_pct")
    for k in pct_keys:
        v = _safe_float(q.get(k))
        if v is not None:
            pct = v
            # 防止美股夜盘把 24H 标的的 effective_pct 置 0.0 掩盖真实 pct_change
            if k == "effective_pct" and abs(v) < 1e-9:
                alt = _safe_float(q.get("pct_change"))
                if alt is not None and abs(alt) > 1e-9:
                    pct = alt
            break
    return px, pct


def _short_sr_tag(lv_key: str, role: str) -> str:
    k = str(lv_key or "").upper()
    if role == "SUPPORT" and k.startswith("R"):
        return f"旧{k}"
    if role == "RESISTANCE" and k.startswith("S"):
        return f"旧{k}"
    return k


def _build_linked_etf_line(
    ticker: str,
    quote_lookup: Dict[str, Any],
    sr_anchors: Optional[Dict[str, Any]] = None,
) -> str:
    pairs = {
        "QQQ": ("TQQQ", "SQQQ"),
        "SOXX": ("SOXL", "SOXS"),
        "TQQQ": ("QQQ", "SQQQ"),
        "SQQQ": ("QQQ", "TQQQ"),
        "SOXL": ("SOXX", "SOXS"),
        "SOXS": ("SOXX", "SOXL"),
    }
    sub_a, sub_b = pairs.get(ticker, ("", ""))
    rich_lines: List[str] = []
    compact_parts: List[str] = []
    has_rich_detail = False

    for sub in (sub_a, sub_b):
        if not sub:
            continue
        px, pct = _extract_quote_price_pct(sub, quote_lookup)
        if px is None:
            continue
        pct_s = f" (`{pct:+.2f}%`)" if pct is not None else ""
        base_s = f"**{sub}** `${px:.2f}`{pct_s}"
        compact_parts.append(base_s)

        levels, vwap = _extract_sr_levels(sub, sr_anchors, quote_lookup)
        extras: List[str] = []
        if vwap is not None and vwap > 0:
            v_rel = "上" if px >= vwap else "下"
            extras.append(f"VWAP `${vwap:.2f}`({v_rel})")

        if levels:
            below = [(k, p) for k, p, _ in levels if p <= px]
            above = [(k, p) for k, p, _ in levels if p > px]
            sr_bits: List[str] = []
            if below:
                sk, sp = below[-1]
                sr_bits.append(f"支 `{_short_sr_tag(sk, 'SUPPORT')} ${sp:.2f}`")
            if above:
                rk, rp = above[0]
                sr_bits.append(f"阻 `{_short_sr_tag(rk, 'RESISTANCE')} ${rp:.2f}`")
            if sr_bits:
                extras.append(" / ".join(sr_bits))

        if extras:
            has_rich_detail = True
            rich_lines.append(f"　▸ {base_s} ｜ " + " ｜ ".join(extras))
        else:
            rich_lines.append(f"　▸ {base_s}")

    label_hdr = "关联母指数与镜像杠杆" if ticker in LEVERAGED_3X_TICKERS else "关联 3X 杠杆战术点位"
    if not compact_parts:
        return f"🔗 **{label_hdr}**：实时报价同步中"
    if has_rich_detail:
        return f"🔗 **{label_hdr}**：\n" + "\n".join(rich_lines)
    return f"🔗 **关联 3X 杠杆**：" + " ｜ ".join(compact_parts)


def _extract_sr_levels(
    ticker: str,
    sr_anchors: Optional[Dict[str, Any]],
    quote_lookup: Dict[str, Any],
) -> Tuple[List[Tuple[str, float, str]], Optional[float]]:
    """
    从 daily_sr_anchors (或 quote_lookup) 提取 S2/S1/R1/R2 静态点位与日内 VWAP。
    返回 (levels, vwap)，其中 levels 为按价格升序排列的 [(key, price, source), ...]。
    """
    tk_u = str(ticker or "").strip().upper()
    anc: Dict[str, Any] = {}
    if isinstance(sr_anchors, dict):
        inner = sr_anchors.get("anchors") if isinstance(sr_anchors.get("anchors"), dict) else sr_anchors
        cand = inner.get(tk_u) if isinstance(inner, dict) else None
        if isinstance(cand, dict):
            anc = cand

    q = quote_lookup.get(tk_u) if isinstance(quote_lookup.get(tk_u), dict) else {}

    def _pick(keys: Tuple[str, ...]) -> Optional[float]:
        for src in (anc, q):
            if not isinstance(src, dict):
                continue
            for k in keys:
                v = _safe_float(src.get(k))
                if v is not None and v > 0:
                    return round(v, 2)
        return None

    def _pick_src(key: str) -> str:
        raw = str((anc.get(key) if isinstance(anc, dict) else "") or "").strip().upper()
        if raw == "REAL_CHIPS":
            return "真实筹码"
        if raw == "GAP_PULLBACK":
            return "缺口回撤"
        if raw == "ATR_ESTIMATE":
            return "ATR估算"
        return ""

    specs = [
        ("S2", ("anchor_s2", "s2"), _pick_src("s2_source")),
        ("S1", ("anchor_s1", "s1"), _pick_src("s1_source")),
        ("R1", ("anchor_r1", "r1"), _pick_src("r1_source")),
        ("R2", ("anchor_r2", "r2"), _pick_src("r2_source")),
    ]
    levels: List[Tuple[str, float, str]] = []
    seen_px: set = set()
    for lv_key, keys, src_cn in specs:
        px = _pick(keys)
        if px is not None and px > 0 and px not in seen_px:
            levels.append((lv_key, px, src_cn))
            seen_px.add(px)
    levels.sort(key=lambda x: x[1])

    vwap = _safe_float(q.get("vwap")) if isinstance(q, dict) else None
    if vwap is not None and vwap <= 0:
        vwap = None
    return levels, vwap


def _format_sr_level_name(level_key: str, role: str) -> str:
    """
    根据点位类型与当前多空角色生成直观中文名称（支持顶底互换 旧R1/旧S1）。
    role: "SUPPORT" 或 "RESISTANCE"
    """
    k = str(level_key or "").upper()
    if role == "SUPPORT":
        if k == "S1":
            return "一级支撑 S1"
        if k == "S2":
            return "二级支撑 S2"
        if k == "R1":
            return "旧R1 互换支撑"
        if k == "R2":
            return "旧R2 互换支撑"
        return f"支撑 {k}"
    # RESISTANCE
    if k == "R1":
        return "一级阻力 R1"
    if k == "R2":
        return "二级阻力 R2"
    if k == "S1":
        return "旧S1 反压阻力"
    if k == "S2":
        return "旧S2 反压阻力"
    return f"阻力 {k}"


def _fmt_px(val: float, ticker: str = "") -> str:
    """按标的类型格式化价格：KOSPI 等点数指数严格不带 `$`（如 `5,401.17 pt`），黄金/BTC 带千分位 `$`，美股带 `$`。"""
    tk_u = str(ticker or "").strip().upper()
    if tk_u in POINTS_UNIT_TICKERS:
        return f"{val:,.2f} pt"
    if tk_u in CONTINUOUS_24H_TICKERS:
        return f"${val:,.2f}"
    return f"${val:.2f}"


def _is_24h_ticker_open(ticker: str, cur_et: datetime, forecast_item: Optional[Dict[str, Any]] = None) -> bool:
    """
    24H 连续品种交易时段门控：
    - BTC-USD：7x24 全天候开市；
    - XAUUSD：国际伦敦金现货周一~周五 24H（美东周五 17:00 ~ 周日 18:00 休市，或 forecast 显式标记 is_weekend_closed）。
    """
    tk_u = str(ticker or "").strip().upper()
    if tk_u == "BTC-USD":
        return True
    if tk_u == "XAUUSD":
        if isinstance(forecast_item, dict) and forecast_item.get("is_weekend_closed"):
            return False
        wd = cur_et.weekday()  # Mon=0 .. Sun=6
        hm = cur_et.hour * 60 + cur_et.minute
        if wd == 4 and hm >= 17 * 60:
            return False
        if wd == 5:
            return False
        if wd == 6 and hm < 18 * 60:
            return False
        return True
    return False


def _get_us_ext_sr_window(cur_et: datetime, session_code: Optional[str] = None) -> str:
    """
    美股延展黄金活跃窗判断（仅支持 S/R 关键位提醒，严禁在盘前/盘后推蓝带）：
    - 盘前黄金窗：美东交易日 07:00 ~ 09:29 ET -> 返回 "PRE"
    - 盘后黄金窗：美东交易日 收盘(16:00 / 半日市13:00) ~ 收盘+150m(18:30 / 15:30 ET) -> 返回 "POST"
    - 其余时段（含周末、09:30~09:44 开盘杂波窗、深夜极薄夜盘）-> 返回 ""
    """
    if cur_et.weekday() >= 5:
        return ""
    if session_code is not None and str(session_code).upper() in ("WEEKEND", "OVERNIGHT"):
        return ""
    try:
        import us_market_calendar as _umc
        if hasattr(_umc, "is_us_market_holiday") and _umc.is_us_market_holiday(cur_et.date()):
            return ""
        close_min = _umc.get_us_market_close_minutes(cur_et.date())
    except Exception:
        close_min = 16 * 60
    hm = cur_et.hour * 60 + cur_et.minute
    if 7 * 60 <= hm < 9 * 60 + 30:
        if session_code is None or str(session_code).upper() == "PRE_MARKET":
            return "PRE"
    if close_min <= hm <= close_min + 150:
        if session_code is None or str(session_code).upper() == "POST_MARKET":
            return "POST"
    return ""


def _build_compact_linked_line(
    ticker: str,
    quote_lookup: Dict[str, Any],
) -> str:
    pairs = {
        "SPY": ("QQQ", "VIXY"),
        "QQQ": ("TQQQ", "SQQQ"),
        "SOXX": ("SOXL", "SOXS"),
        "SMH": ("SOXL", "SOXS"),
        "TQQQ": ("QQQ", "SQQQ"),
        "SQQQ": ("QQQ", "TQQQ"),
        "SOXL": ("SOXX", "SOXS"),
        "SOXS": ("SOXX", "SOXL"),
        "KOSPI": ("KORU", "SOXX"),
        "SKHYNIX": ("KOSPI", "SAMSUNG"),
        "SAMSUNG": ("KOSPI", "SKHYNIX"),
        "XAUUSD": ("GLD", "BTC-USD"),
        "BTC-USD": ("MSTR", "XAUUSD"),
        "NVDA": ("SOXX", "QQQ"),
        "TSM": ("SOXX", "QQQ"),
        "AVGO": ("SOXX", "QQQ"),
        "MU": ("SOXX", "QQQ"),
        "AMD": ("SOXX", "QQQ"),
        "TSLA": ("QQQ", "SPY"),
        "COHR": ("SOXX", "QQQ"),
        "LITE": ("SOXX", "QQQ"),
        "APLD": ("QQQ", "SOXX"),
    }
    sub_a, sub_b = pairs.get(ticker, ("", ""))
    parts: List[str] = []
    for sub in (sub_a, sub_b):
        if not sub:
            continue
        px, pct = _extract_quote_price_pct(sub, quote_lookup)
        if px is None:
            continue
        pct_s = f" (`{pct:+.2f}%`)" if pct is not None else ""
        parts.append(f"**{sub}** `{_fmt_px(px, sub)}`{pct_s}")
    if not parts:
        return "关联：实时报价同步中"
    return "关联：" + " ｜ ".join(parts)


def _evaluate_sr_level_step(
    lv_state: Optional[Dict[str, Any]],
    cur_px: float,
    lv_px: float,
    near_pct: float,
    strong_break_pct: float,
    confirm_margin_pct: float = SR_CONFIRM_MARGIN_PCT,
    confirm_polls: int = SR_CONFIRM_POLLS,
    level_key: str = "",
) -> Tuple[Dict[str, Any], Optional[str], str]:
    """
    单档位 S/R 哨兵状态机（支持接近防刷屏重武装 + 连续2次轮询/强突破确认 + 顶底互换）。
    返回 (new_lv_state, event_code_or_None, role_at_event)。
    - side == "ABOVE": 现价在档位上方 -> 该档位当前充当 SUPPORT
    - side == "BELOW": 现价在档位下方 -> 该档位当前充当 RESISTANCE
    """
    if cur_px <= 0 or lv_px <= 0:
        return (dict(lv_state or {"side": "BELOW", "above_streak": 0, "below_streak": 0, "near_armed": True})), None, "RESISTANCE"

    rel = (cur_px - lv_px) / lv_px
    rearm_pct = near_pct * SR_NEAR_REARM_MULT
    lk_u = str(level_key or "").upper()

    # 当日首次观测：严格防“贴线摸高几分钱被误初始化为旧R1互换支撑”
    # R1/R2 只有明显越过 strong_break_pct 才初始化为 ABOVE (旧R1支撑)；S1/S2 只有明显跌破 strong_break_pct 才初始化为 BELOW (旧S1阻力)
    if not isinstance(lv_state, dict) or lv_state.get("side") not in ("ABOVE", "BELOW"):
        if lk_u.startswith("R"):
            init_side = "ABOVE" if rel >= strong_break_pct else "BELOW"
        elif lk_u.startswith("S"):
            init_side = "BELOW" if (-rel) >= strong_break_pct else "ABOVE"
        else:
            init_side = "ABOVE" if cur_px >= lv_px else "BELOW"

        dist = abs(rel)
        new_st = {
            "side": init_side,
            "above_streak": 1 if (init_side == "BELOW" and cur_px > lv_px) else 0,
            "below_streak": 1 if (init_side == "ABOVE" and cur_px < lv_px) else 0,
            "near_armed": True,
        }
        if dist <= near_pct:
            new_st["near_armed"] = False
            if init_side == "ABOVE":
                return new_st, "NEAR_SUPPORT", "SUPPORT"
            return new_st, "NEAR_RESISTANCE", "RESISTANCE"
        return new_st, None, ("SUPPORT" if init_side == "ABOVE" else "RESISTANCE")

    side = str(lv_state["side"])
    above_streak = int(lv_state.get("above_streak", 0) or 0)
    below_streak = int(lv_state.get("below_streak", 0) or 0)
    near_armed = bool(lv_state.get("near_armed", True))

    if side == "BELOW":
        # 该档位当前作为 RESISTANCE（阻力位）在现价上方
        if cur_px > lv_px:
            above_streak += 1
            below_streak = 0
            confirmed = (
                (above_streak >= confirm_polls and rel >= confirm_margin_pct)
                or (rel >= strong_break_pct)
            )
            if confirmed:
                return (
                    {"side": "ABOVE", "above_streak": 0, "below_streak": 0, "near_armed": False},
                    "CONFIRMED_BREAK_RESISTANCE",
                    "RESISTANCE",
                )
            return (
                {"side": "BELOW", "above_streak": above_streak, "below_streak": 0, "near_armed": near_armed},
                None,
                "RESISTANCE",
            )
        # 仍在阻力下方
        above_streak = 0
        dist = (lv_px - cur_px) / lv_px
        if dist > rearm_pct:
            near_armed = True
        elif dist <= near_pct and near_armed:
            return (
                {"side": "BELOW", "above_streak": 0, "below_streak": 0, "near_armed": False},
                "NEAR_RESISTANCE",
                "RESISTANCE",
            )
        return (
            {"side": "BELOW", "above_streak": 0, "below_streak": 0, "near_armed": near_armed},
            None,
            "RESISTANCE",
        )

    # side == "ABOVE": 该档位当前作为 SUPPORT（支撑带）在现价下方
    if cur_px < lv_px:
        below_streak += 1
        above_streak = 0
        drop_rel = -rel
        confirmed = (
            (below_streak >= confirm_polls and drop_rel >= confirm_margin_pct)
            or (drop_rel >= strong_break_pct)
        )
        if confirmed:
            return (
                {"side": "BELOW", "above_streak": 0, "below_streak": 0, "near_armed": False},
                "CONFIRMED_BREAK_SUPPORT",
                "SUPPORT",
            )
        return (
            {"side": "ABOVE", "above_streak": 0, "below_streak": below_streak, "near_armed": near_armed},
            None,
            "SUPPORT",
        )

    # 仍在支撑上方
    below_streak = 0
    dist = (cur_px - lv_px) / lv_px
    if dist > rearm_pct:
        near_armed = True
    elif dist <= near_pct and near_armed:
        return (
            {"side": "ABOVE", "above_streak": 0, "below_streak": 0, "near_armed": False},
            "NEAR_SUPPORT",
            "SUPPORT",
        )
    return (
        {"side": "ABOVE", "above_streak": 0, "below_streak": 0, "near_armed": near_armed},
        None,
        "SUPPORT",
    )


def _post_discord_embed(
    webhook_url: str,
    embed: Dict[str, Any],
    username: str = "小豆泥·蓝色波动带哨兵",
    bot_token: str = "",
    channel_id: str = "",
) -> bool:
    if _external_alerts_disabled():
        return False

    # 1. 若显式配置了专属 Webhook，走 Webhook
    if webhook_url:
        payload = {"username": username, "embeds": [embed]}
        req = urllib.request.Request(
            webhook_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "User-Agent": "USMarketRadar-BandSentinel/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except Exception as e:
            print(f"  [!] 💬 蓝色波动带 Webhook 推送失败: {e}")
            return False

    # 2. 默认用群里的「量化」Discord 机器人直接发到 #聊天室
    if bot_token and channel_id:
        api_url = f"https://discord.com/api/v10/channels/{channel_id}/messages"
        payload = {"embeds": [embed]}
        req = urllib.request.Request(
            api_url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bot {bot_token}",
                "Content-Type": "application/json",
                "User-Agent": "DiscordBot (https://github.com/2827173579/us-market-radar, 1.0)",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return 200 <= getattr(resp, "status", 200) < 300
        except Exception as e:
            print(f"  [!] 💬 蓝色波动带 Bot 直发 #聊天室 失败: {e}")
            return False

    # 3. 无 Bot Token 时回落到 Claw Webhook
    fb_wh = get_fallback_claw_webhook_url()
    if fb_wh:
        return _post_discord_embed(fb_wh, embed, username=username)

    return False


def dispatch_qqq_soxx_band_alerts(
    intraday_forecasts: Optional[Dict[str, Any]],
    macro_data: Optional[Dict[str, Any]] = None,
    stocks_data: Any = None,
    now_et: Optional[datetime] = None,
    session_code: Optional[str] = None,
    webhook_url: Optional[str] = None,
    state_path: Optional[str] = None,
    tickers: Tuple[str, ...] = BAND_WATCH_TICKERS,
    cooldown_sec: float = BAND_EVENT_COOLDOWN_SEC,
    sr_anchors: Optional[Dict[str, Any]] = None,
    sr_cooldown_sec: float = SR_EVENT_COOLDOWN_SEC,
    sr_tickers: Optional[Tuple[str, ...]] = None,
    lev_cooldown_sec: float = BAND_3X_COOLDOWN_SEC,
    sr_touch_diag: Optional[Dict[str, Any]] = None,
    use_wallclock_slot: bool = False,
) -> Dict[str, Any]:
    with _DISPATCH_LOCK:
        return _dispatch_qqq_soxx_band_alerts_unlocked(
            intraday_forecasts=intraday_forecasts,
            macro_data=macro_data,
            stocks_data=stocks_data,
            now_et=now_et,
            session_code=session_code,
            webhook_url=webhook_url,
            state_path=state_path,
            tickers=tickers,
            cooldown_sec=cooldown_sec,
            sr_anchors=sr_anchors,
            sr_cooldown_sec=sr_cooldown_sec,
            sr_tickers=sr_tickers,
            lev_cooldown_sec=lev_cooldown_sec,
            sr_touch_diag=sr_touch_diag,
            use_wallclock_slot=use_wallclock_slot,
        )


def _dispatch_qqq_soxx_band_alerts_unlocked(
    intraday_forecasts: Optional[Dict[str, Any]],
    macro_data: Optional[Dict[str, Any]] = None,
    stocks_data: Any = None,
    now_et: Optional[datetime] = None,
    session_code: Optional[str] = None,
    webhook_url: Optional[str] = None,
    state_path: Optional[str] = None,
    tickers: Tuple[str, ...] = BAND_WATCH_TICKERS,
    cooldown_sec: float = BAND_EVENT_COOLDOWN_SEC,
    sr_anchors: Optional[Dict[str, Any]] = None,
    sr_cooldown_sec: float = SR_EVENT_COOLDOWN_SEC,
    sr_tickers: Optional[Tuple[str, ...]] = None,
    lev_cooldown_sec: float = BAND_3X_COOLDOWN_SEC,
    sr_touch_diag: Optional[Dict[str, Any]] = None,
    use_wallclock_slot: bool = False,
) -> Dict[str, Any]:
    """
    监测 QQQ / SOXX / TQQQ / SQQQ / SOXL / SOXS 蓝色波动带 (P25~P75) 上下沿穿越，
    以及 QQQ / SOXX 支撑带/阻力位接近与确认突破/砸破，并发送 Discord Embed。
    返回 {"sent": [...], "transitions": [...], "sr_sent": [...], "sr_events": [...], "blocked_reason": str}
    """
    res: Dict[str, Any] = {
        "sent": [],
        "transitions": [],
        "sr_sent": [],
        "sr_events": [],
        "blocked_reason": "",
    }

    cur_et = now_et or datetime.now(ET_TZ)
    cur_kst = cur_et.astimezone(KST_TZ)
    cur_utc = cur_et.astimezone(timezone.utc)
    day_et = cur_et.strftime("%Y-%m-%d")
    day_kst = cur_kst.strftime("%Y-%m-%d")
    day_utc = cur_utc.strftime("%Y-%m-%d")

    hm_et = cur_et.hour * 60 + cur_et.minute
    try:
        import us_market_calendar as _umc
        end_min_et = _umc.get_us_market_close_minutes(cur_et.date()) - 10
    except Exception:
        end_min_et = 15 * 60 + 50
    us_session_ok = (session_code is None) or (str(session_code).upper() == "REGULAR")
    us_open = (cur_et.weekday() < 5) and us_session_ok and (9 * 60 + 45 <= hm_et <= end_min_et)

    hm_kst = cur_kst.hour * 60 + cur_kst.minute
    # 韩交所 KRX 正规盘 09:00~15:30 KST，避开首 15 分钟集合竞价与尾盘 10 分钟 -> 09:15~15:20 KST
    krx_open = (cur_kst.weekday() < 5) and (9 * 60 + 15 <= hm_kst <= 15 * 60 + 20)

    # 美股盘前 (07:00-09:30 ET) / 盘后 (16:00-18:30 ET) 黄金活跃窗（仅开放精选 8 标的 S/R 提醒，严禁推蓝带）
    ext_sr_window = "" if us_open else _get_us_ext_sr_window(cur_et, session_code=session_code)

    # 美股 23/5 维护期静默护盾（20:00-21:00 ET 清算维护 & 03:55-04:00 ET 交接缓冲）：
    # 暂停所有美股盘口/保护告警，纯加密 BTC-USD / 24H 商品 / 韩股 KRX 均不受影响！
    us_mute_reason = ""
    try:
        import us_session_23x5 as _u235_cbs
        _us_muted, _us_mute_reason = _u235_cbs.is_us_alert_muted_now(cur_et)
        if _us_muted:
            us_open = False
            ext_sr_window = ""
            us_mute_reason = _us_mute_reason
    except Exception:
        pass

    # 预先构建输入标的集合，确保仅对实际携带数据的 24H / 延展标的放行（兼容纯美股单测门控）
    pre_by_tk = intraday_forecasts.get("by_ticker") if (isinstance(intraday_forecasts, dict) and isinstance(intraday_forecasts.get("by_ticker"), dict)) else {}
    pre_quote_keys: set = set()
    if isinstance(macro_data, dict):
        pre_quote_keys.update(str(k).upper() for k in macro_data.keys())
    if isinstance(stocks_data, dict):
        pre_quote_keys.update(str(k).upper() for k in stocks_data.keys())
    elif isinstance(stocks_data, (list, tuple)):
        for _s in stocks_data:
            if isinstance(_s, dict) and _s.get("ticker"):
                pre_quote_keys.add(str(_s["ticker"]).upper())
    pre_sr_inner = {}
    if isinstance(sr_anchors, dict):
        pre_sr_inner = sr_anchors.get("anchors") if isinstance(sr_anchors.get("anchors"), dict) else sr_anchors

    def _is_ticker_active_now(tk: str, for_sr: bool = False) -> bool:
        if tk in KRX_INDEX_TICKERS:
            return krx_open
        if tk in CONTINUOUS_24H_TICKERS:
            f_item = pre_by_tk.get(tk) if isinstance(pre_by_tk, dict) else None
            if not _is_24h_ticker_open(tk, cur_et, forecast_item=f_item):
                return False
            has_data = (tk in pre_by_tk) or (tk in pre_quote_keys) or (for_sr and isinstance(pre_sr_inner, dict) and tk in pre_sr_inner)
            return bool(has_data)
        if us_open:
            return True
        if for_sr and ext_sr_window and tk in EXT_SR_WATCH_TICKERS:
            has_sr_or_q = (tk in pre_quote_keys) or (isinstance(pre_sr_inner, dict) and tk in pre_sr_inner)
            return bool(has_sr_or_q)
        return False

    if sr_tickers is not None:
        eff_sr_tickers: Tuple[str, ...] = tuple(sr_tickers)
    elif tuple(tickers) == BAND_WATCH_TICKERS:
        eff_sr_tickers = SR_WATCH_TICKERS
    else:
        eff_sr_tickers = tuple(t for t in SR_WATCH_TICKERS if t in tickers) or tuple(tickers)

    active_band_tickers = tuple(tk for tk in tickers if _is_ticker_active_now(tk, for_sr=False))
    active_sr_tickers = tuple(tk for tk in eff_sr_tickers if _is_ticker_active_now(tk, for_sr=True))

    if not active_band_tickers and not active_sr_tickers:
        if us_mute_reason:
            res["blocked_reason"] = us_mute_reason
        elif cur_et.weekday() >= 5 and cur_kst.weekday() >= 5:
            res["blocked_reason"] = "WEEKEND"
        elif session_code is not None and str(session_code).upper() != "REGULAR":
            res["blocked_reason"] = f"SESSION_{str(session_code).upper()}"
        elif cur_et.weekday() >= 5:
            res["blocked_reason"] = "WEEKEND"
        else:
            res["blocked_reason"] = "OUTSIDE_0945_1550_ET"
        return res

    forecasts_valid = True
    by_ticker: Dict[str, Any] = {}
    doc_date = ""
    slots: List[str] = []
    if not isinstance(intraday_forecasts, dict):
        forecasts_valid = False
        res["blocked_reason"] = "NO_FORECAST_DATA"
    else:
        by_ticker_raw = intraday_forecasts.get("by_ticker")
        doc_date = str(intraday_forecasts.get("forecast_date") or "")
        slots = intraday_forecasts.get("time_slots") or []
        if not isinstance(by_ticker_raw, dict) or not by_ticker_raw:
            forecasts_valid = False
            res["blocked_reason"] = "EMPTY_FORECASTS"
        else:
            by_ticker = by_ticker_raw
            # 仅当所有活跃标的都没有匹配当日日期时才标记 STALE_FORECAST_DATE（24H 滚动品种只要 status==continuous_24h 即视为有效）
            any_fresh = False
            for tk in active_band_tickers:
                it = by_ticker.get(tk)
                if not isinstance(it, dict):
                    continue
                if tk in CONTINUOUS_24H_TICKERS and str(it.get("status") or "").lower() == "continuous_24h":
                    any_fresh = True
                    break
                tk_day = day_kst if tk in KRX_INDEX_TICKERS else day_et
                it_date = str(it.get("forecast_date") or doc_date or "")
                if it_date == tk_day:
                    any_fresh = True
                    break
            if not any_fresh and doc_date and doc_date != day_et and doc_date != day_kst and doc_date != day_utc:
                forecasts_valid = False
                res["blocked_reason"] = "STALE_FORECAST_DATE"

    quote_lookup: Dict[str, Any] = {}
    if isinstance(stocks_data, (list, tuple)):
        for s in stocks_data:
            if isinstance(s, dict) and s.get("ticker"):
                quote_lookup[str(s["ticker"]).upper()] = s
    elif isinstance(stocks_data, dict):
        for k, v in stocks_data.items():
            quote_lookup[str(k).upper()] = v
    if isinstance(macro_data, dict):
        for k, v in macro_data.items():
            quote_lookup[str(k).upper()] = v

    has_any_sr = False
    for tk in active_sr_tickers:
        lvs, _ = _extract_sr_levels(tk, sr_anchors, quote_lookup)
        if lvs:
            has_any_sr = True
            break

    if not forecasts_valid and not has_any_sr:
        return res
    if has_any_sr and not forecasts_valid:
        res["blocked_reason"] = ""

    st_file = state_path or DEFAULT_STATE_PATH
    state = _load_json(st_file)
    if not isinstance(state, dict):
        state = {}
    state.setdefault("date_et", day_et)
    state["date_et"] = day_et
    state["date_kst"] = day_kst
    tk_states = state.setdefault("tickers", {})
    sr_states = state.setdefault("sr_tickers", {})

    wh_url = webhook_url if webhook_url is not None else get_band_webhook_url()
    bot_tok, bot_ch = get_band_bot_target()
    now_ts = time.time()
    state_dirty = False

    try:
        import shared_alert_state
        has_shared = True
    except Exception:
        shared_alert_state = None
        has_shared = False

    # ── Part A: 蓝色波动带 (P25~P75) 四向穿越监测（美股 1X/3X + 韩盘 + 24H 黄金/BTC） ──
    for tk in (active_band_tickers if forecasts_valid else ()):
        is_krx = tk in KRX_INDEX_TICKERS
        is_24h = tk in CONTINUOUS_24H_TICKERS
        tk_day = day_utc if is_24h else (day_kst if is_krx else day_et)
        tz_label = "UTC" if is_24h else ("KST" if is_krx else "ET")
        cur_local = cur_utc if is_24h else (cur_kst if is_krx else cur_et)

        item = by_ticker.get(tk)
        if not isinstance(item, dict):
            continue
        item_status = str(item.get("status") or "").lower()
        if is_24h:
            if item_status != "continuous_24h":
                continue
            if tk == "XAUUSD" and item.get("is_weekend_closed"):
                continue
        else:
            if item_status != "ok":
                continue
            item_date = str(item.get("forecast_date") or doc_date or "")
            if item_date != tk_day:
                continue

        p25_list = item.get("p25_prices") or []
        p50_list = item.get("p50_prices") or []
        p75_list = item.get("p75_prices") or []
        act_list = item.get("actual_prices") or []
        tk_slots = item.get("time_slots") or slots
        div = item.get("divergence") or {}

        if is_24h:
            # 24H 滚动波动带：直接取最新有效末尾槽位（不套用美股 09:30 / 韩盘 09:00 墙钟槽位）
            latest_slot = None
            for i in range(min(len(p25_list), len(p75_list)) - 1, -1, -1):
                vp25 = _safe_float(p25_list[i])
                vp75 = _safe_float(p75_list[i])
                if vp25 and vp25 > 0 and vp75 and vp75 > 0:
                    latest_slot = i
                    break
            if latest_slot is None:
                continue
            idx = int(latest_slot)
        else:
            latest_slot = item.get("latest_slot")
            if latest_slot is None:
                latest_slot = div.get("latest_slot")
            if latest_slot is None:
                for i in range(min(len(act_list), len(p75_list)) - 1, -1, -1):
                    v = _safe_float(act_list[i])
                    if v is not None and v > 0:
                        latest_slot = i
                        break
            if use_wallclock_slot and len(p75_list) > 3:
                hm_loc = cur_local.hour * 60 + cur_local.minute
                open_min_loc = 9 * 60 if is_krx else (9 * 60 + 30)
                wc_slot = (hm_loc - open_min_loc) // 5
                if wc_slot >= 3:
                    latest_slot = min(len(p75_list) - 1, wc_slot)
            if latest_slot is None or int(latest_slot) < 3:
                continue
            idx = int(latest_slot)
        if idx >= len(p25_list) or idx >= len(p75_list):
            continue

        p25 = _safe_float(p25_list[idx], 0.0) or 0.0
        p50 = _safe_float(p50_list[idx], (p25 + (_safe_float(p75_list[idx], 0.0) or 0.0)) / 2.0) or 0.0
        p75 = _safe_float(p75_list[idx], 0.0) or 0.0
        if p25 <= 0 or p75 <= 0:
            continue

        live_px, live_pct = _extract_quote_price_pct(tk, quote_lookup)
        cur_px = live_px or _safe_float(div.get("actual_price")) or _safe_float(act_list[idx] if idx < len(act_list) else None)
        if cur_px is None or cur_px <= 0:
            continue

        raw_rec = tk_states.get(tk) or {}
        rec = raw_rec if (raw_rec.get("date") == tk_day or (raw_rec.get("date") is None and state.get("date_et") == tk_day)) else {}
        prev_zone = rec.get("zone")
        if prev_zone is None and idx - 1 >= (0 if is_24h else 3) and idx - 1 < len(act_list):
            prev_act = _safe_float(act_list[idx - 1])
            prev_p25 = _safe_float(p25_list[idx - 1], 0.0) or 0.0
            prev_p75 = _safe_float(p75_list[idx - 1], 0.0) or 0.0
            if prev_act and prev_p25 > 0 and prev_p75 > 0:
                prev_zone = classify_band_zone(prev_act, prev_p25, prev_p75)

        is_3x = tk in LEVERAGED_3X_TICKERS
        is_inv = tk in INVERSE_3X_TICKERS
        if is_24h:
            tk_hyst = BAND_24H_HYSTERESIS_MAP.get(tk, 0.0015)
            tk_cd = BAND_24H_COOLDOWN_MAP.get(tk, 900.0) if cooldown_sec == BAND_EVENT_COOLDOWN_SEC else cooldown_sec
        else:
            tk_hyst = BAND_3X_HYSTERESIS_PCT if is_3x else BAND_HYSTERESIS_PCT
            tk_cd = lev_cooldown_sec if is_3x else cooldown_sec

        new_zone, event_code = evaluate_band_transition(prev_zone, cur_px, p25, p75, hyst_pct=tk_hyst)
        if prev_zone != new_zone or raw_rec.get("date") != tk_day:
            state_dirty = True

        if event_code is None:
            tk_states[tk] = {
                "date": tk_day,
                "zone": new_zone,
                "last_price": round(cur_px, 4),
                "last_slot": idx,
                "last_events": rec.get("last_events") or {},
            }
            continue

        res["transitions"].append({"ticker": tk, "from": prev_zone, "to": new_zone, "event": event_code, "price": cur_px})

        last_events = dict(rec.get("last_events") or {})
        last_ev_ts = float(last_events.get(event_code, 0.0) or 0.0)
        dedupe_key = f"{tk_day}:BLUE_BAND:{tk}:{event_code}"

        cooldown_hit = (now_ts - last_ev_ts) < tk_cd
        shared_hit = bool(has_shared and shared_alert_state.is_sent(dedupe_key, max_age=tk_cd))

        if not cooldown_hit and not shared_hit:
            meta = EVENT_META[event_code]
            slot_time = (
                cur_local.strftime("%H:%M")
                if (use_wallclock_slot or is_24h)
                else ((tk_slots[idx] if idx < len(tk_slots) else "") or str(div.get("latest_time") or cur_local.strftime("%H:%M")))
            )
            pct_day_s = f" (`{live_pct:+.2f}%`)" if live_pct is not None else ""
            edge_short = "P75" if "UPPER" in event_code else "P25"
            edge_px = p75 if "UPPER" in event_code else p25
            edge_diff = ((cur_px - edge_px) / edge_px * 100.0) if edge_px > 0 else 0.0

            tk_tag = f"{tk} · 3X" if is_3x else (f"{tk} · 韩盘" if is_krx else (f"{tk} · 24H" if is_24h else tk))
            inv_note = " ｜ 反向3X防损耗" if is_inv else ""
            band_lbl = "24H蓝带" if is_24h else "蓝带"
            title = f"{meta['emoji']} 【{tk_tag}】{meta['label']}"
            desc_lines = [
                f"现价 **`{_fmt_px(cur_px, tk)}`**{pct_day_s} ｜ {edge_short} `{_fmt_px(edge_px, tk)}` (`{edge_diff:+.2f}%`) ｜ {band_lbl} `{_fmt_px(p25, tk)}~{_fmt_px(p75, tk)}`",
                f"{_build_compact_linked_line(tk, quote_lookup)}{inv_note}",
            ]
            embed = {
                "title": title,
                "description": "\n".join(desc_lines),
                "color": meta["color"],
                "footer": {"text": f"蓝带哨兵 · {slot_time} {tz_label}"},
            }
            if _post_discord_embed(wh_url, embed, bot_token=bot_tok, channel_id=bot_ch):
                last_events[event_code] = now_ts
                state_dirty = True
                if has_shared:
                    shared_alert_state.mark(dedupe_key, "BAND_SENTINEL")
                res["sent"].append({
                    "ticker": tk,
                    "event": event_code,
                    "label": meta["label"],
                    "price": cur_px,
                    "p25": p25,
                    "p75": p75,
                })

        tk_states[tk] = {
            "date": tk_day,
            "zone": new_zone,
            "last_price": round(cur_px, 4),
            "last_slot": idx,
            "last_events": last_events,
        }

    # ── Part B: 支撑带 / 阻力位 (S2/S1/R1/R2) 接近 & 确认冲破/砸破监测（美股正规/延展 + 韩盘 + 24H 黄金/BTC） ──
    for tk in active_sr_tickers:
        is_krx = tk in KRX_INDEX_TICKERS
        is_24h = tk in CONTINUOUS_24H_TICKERS
        is_us_ext = (not is_krx) and (not is_24h) and (not us_open) and bool(ext_sr_window)
        ext_cn = "盘前" if ext_sr_window == "PRE" else ("盘后" if ext_sr_window == "POST" else "")
        tk_day = day_utc if is_24h else (day_kst if is_krx else day_et)
        tz_label = "UTC" if is_24h else ("KST" if is_krx else "ET")
        now_hm = (cur_utc if is_24h else (cur_kst if is_krx else cur_et)).strftime("%H:%M")

        # 盘前/盘后薄盘点差过滤：点差 > 25 bps 视为流动性枯竭，静默跳过
        if is_us_ext:
            _q_ext = quote_lookup.get(tk) if isinstance(quote_lookup.get(tk), dict) else {}
            _sp_bps = _safe_float(_q_ext.get("spread_bps"))
            if _sp_bps is not None and _sp_bps > EXT_MAX_SPREAD_BPS:
                continue

        levels, vwap = _extract_sr_levels(tk, sr_anchors, quote_lookup)
        if not levels:
            continue

        live_px, live_pct = _extract_quote_price_pct(tk, quote_lookup)
        cur_px = live_px
        if (cur_px is None or cur_px <= 0) and forecasts_valid:
            item = by_ticker.get(tk)
            if isinstance(item, dict):
                div = item.get("divergence") or {}
                cur_px = _safe_float(div.get("actual_price"))
        if cur_px is None or cur_px <= 0:
            continue

        is_3x = tk in LEVERAGED_3X_TICKERS
        is_inv = tk in INVERSE_3X_TICKERS
        near_pct = SR_NEAR_PCT_MAP.get(tk, 0.0080 if is_3x else 0.0060)
        strong_break_pct = SR_STRONG_BREAK_PCT_MAP.get(tk, 0.0060 if is_3x else 0.0045)
        if is_us_ext:
            strong_break_pct = strong_break_pct * EXT_STRONG_BREAK_MULT
        confirm_margin = SR_3X_CONFIRM_MARGIN_PCT if is_3x else SR_CONFIRM_MARGIN_PCT
        eff_confirm_polls = EXT_CONFIRM_POLLS if is_us_ext else SR_CONFIRM_POLLS
        tk_sr_cd = SR_3X_EVENT_COOLDOWN_SEC if (is_3x and sr_cooldown_sec == SR_EVENT_COOLDOWN_SEC) else sr_cooldown_sec

        td_obj: Optional[Dict[str, Any]] = None
        if isinstance(sr_touch_diag, dict) and isinstance(sr_touch_diag.get(tk), dict):
            td_obj = sr_touch_diag.get(tk)
        elif isinstance(quote_lookup.get(tk), dict) and isinstance(quote_lookup[tk].get("sr_touch_diag"), dict):
            td_obj = quote_lookup[tk].get("sr_touch_diag")

        sr_state_key = f"{tk}:{ext_sr_window}" if is_us_ext else tk
        raw_sr_rec = sr_states.get(sr_state_key) or {}
        sr_rec = raw_sr_rec if (raw_sr_rec.get("date") == tk_day or (raw_sr_rec.get("date") is None and state.get("date_et") == tk_day)) else {}
        lv_map = dict(sr_rec.get("levels") or {})
        sr_last_events = dict(sr_rec.get("last_events") or {})
        if raw_sr_rec.get("date") != tk_day:
            state_dirty = True

        pct_day_s = f" (`{live_pct:+.2f}%`)" if live_pct is not None else ""
        vwap_part = (
            f" ｜ VWAP `{_fmt_px(vwap, tk)}`({'上' if cur_px >= vwap else '下'})"
            if (vwap and vwap > 0 and not is_us_ext)
            else ""
        )

        # 构建零增行附加诊断尾巴（仅在有效时附加到第 2 行）
        diag_tail_bits: List[str] = []
        if is_us_ext:
            _q_ext_t = quote_lookup.get(tk) if isinstance(quote_lookup.get(tk), dict) else {}
            _sp_t = _safe_float(_q_ext_t.get("spread_bps"))
            if _sp_t is not None and _sp_t > 0:
                diag_tail_bits.append(f"点差 `{_sp_t:.0f}bps`")
            diag_tail_bits.append("薄盘参考")
        elif td_obj:
            cmf_v = _safe_float(td_obj.get("cmf_6"))
            if cmf_v is not None and not td_obj.get("is_zero_vol_index"):
                diag_tail_bits.append(f"30m承接 `{cmf_v:+.0f}%`")
            ps_txt = str(td_obj.get("parent_sync_text") or "").strip()
            if ps_txt:
                diag_tail_bits.append(ps_txt)
        diag_tail = (" ｜ " + " ｜ ".join(diag_tail_bits)) if diag_tail_bits else ""
        fired_levels_this_poll: set = set()

        for lv_key, lv_px, lv_src in levels:
            prev_lv_st = lv_map.get(lv_key)
            new_lv_st, sr_ev, role = _evaluate_sr_level_step(
                prev_lv_st,
                cur_px=cur_px,
                lv_px=lv_px,
                near_pct=near_pct,
                strong_break_pct=strong_break_pct,
                confirm_margin_pct=confirm_margin,
                confirm_polls=eff_confirm_polls,
                level_key=lv_key,
            )
            if prev_lv_st != new_lv_st:
                state_dirty = True
            lv_map[lv_key] = new_lv_st

            if sr_ev is None:
                continue

            fired_levels_this_poll.add(lv_key)
            lv_name = _format_sr_level_name(lv_key, role)
            ev_meta = SR_EVENT_META[sr_ev]
            res["sr_events"].append({
                "ticker": tk,
                "level_key": lv_key,
                "level_name": lv_name,
                "level_price": lv_px,
                "event": sr_ev,
                "price": cur_px,
            })

            ev_key = f"{lv_key}:{sr_ev}"
            last_sr_ts = float(sr_last_events.get(ev_key, 0.0) or 0.0)
            dedupe_prefix = f"SR_ANCHOR_{ext_sr_window}" if is_us_ext else "SR_ANCHOR"
            dedupe_key = f"{tk_day}:{dedupe_prefix}:{tk}:{lv_key}:{sr_ev}"

            cooldown_hit = (now_ts - last_sr_ts) < tk_sr_cd
            shared_hit = bool(has_shared and shared_alert_state.is_sent(dedupe_key, max_age=tk_sr_cd))

            if not cooldown_hit and not shared_hit:
                diff_pct = ((cur_px - lv_px) / lv_px * 100.0) if lv_px > 0 else 0.0
                if is_us_ext:
                    tk_tag = f"{tk} · 3X · {ext_cn}" if is_3x else f"{tk} · {ext_cn}"
                else:
                    tk_tag = f"{tk} · 3X" if is_3x else (f"{tk} · 韩盘" if is_krx else (f"{tk} · 24H" if is_24h else tk))
                inv_note = " ｜ 反向3X防损耗" if is_inv else ""
                touch_short = ""
                if not is_us_ext and td_obj and str(td_obj.get("touch_state") or "IDLE") != "IDLE":
                    if not td_obj.get("near_level_key") or str(td_obj.get("near_level_key")) == lv_key:
                        touch_short = str(td_obj.get("touch_short") or "").strip()
                touch_suffix = " · 薄盘参考" if is_us_ext else (f" · {touch_short}" if touch_short else "")
                title = f"{ev_meta['emoji']} 【{tk_tag}】{ev_meta['label']}（{lv_name} {_fmt_px(lv_px, tk)}{touch_suffix}）"
                desc_lines = [
                    f"现价 **`{_fmt_px(cur_px, tk)}`**{pct_day_s}{vwap_part} ｜ 距 {lv_key} `{diff_pct:+.2f}%`",
                    f"{_build_compact_linked_line(tk, quote_lookup)}{diag_tail}{inv_note}",
                ]
                embed = {
                    "title": title,
                    "description": "\n".join(desc_lines),
                    "color": ev_meta["color"],
                    "footer": {"text": f"支撑阻力哨兵 · {now_hm} {tz_label}"},
                }
                if _post_discord_embed(wh_url, embed, username="小豆泥·支撑阻力哨兵", bot_token=bot_tok, channel_id=bot_ch):
                    sr_last_events[ev_key] = now_ts
                    state_dirty = True
                    if has_shared:
                        shared_alert_state.mark(dedupe_key, "SR_SENTINEL")
                    res["sr_sent"].append({
                        "ticker": tk,
                        "level_key": lv_key,
                        "level_name": lv_name,
                        "level_price": lv_px,
                        "event": sr_ev,
                        "label": ev_meta["label"],
                        "price": cur_px,
                        "touch_short": touch_short,
                        "ext_window": ext_sr_window if is_us_ext else "",
                    })

        # 独立高价值动作补发：⚡ 扫损放量收回 (SWEEP_RECLAIM)，仅正规/活跃时段触发，受 60 分钟冷却锁保护
        if not is_us_ext and td_obj and str(td_obj.get("touch_state") or "") == "SWEEP_RECLAIM":
            sw_key = str(td_obj.get("near_level_key") or "S1").upper()
            sw_px = _safe_float(td_obj.get("near_level_px"))
            if sw_px and sw_px > 0 and sw_key not in fired_levels_this_poll:
                ev_key = f"{sw_key}:SWEEP_RECLAIM"
                last_sw_ts = float(sr_last_events.get(ev_key, 0.0) or 0.0)
                dedupe_key = f"{tk_day}:SR_ANCHOR:{tk}:{sw_key}:SWEEP_RECLAIM"
                if (now_ts - last_sw_ts) >= tk_sr_cd and not (has_shared and shared_alert_state.is_sent(dedupe_key, max_age=tk_sr_cd)):
                    diff_pct = ((cur_px - sw_px) / sw_px * 100.0)
                    tk_tag = f"{tk} · 3X" if is_3x else (f"{tk} · 韩盘" if is_krx else (f"{tk} · 24H" if is_24h else tk))
                    inv_note = " ｜ 反向3X防损耗" if is_inv else ""
                    lv_name = _format_sr_level_name(sw_key, "SUPPORT")
                    ev_meta = SR_EVENT_META["SWEEP_RECLAIM"]
                    title = f"{ev_meta['emoji']} 【{tk_tag}】{ev_meta['label']}（{lv_name} {_fmt_px(sw_px, tk)}）"
                    desc_lines = [
                        f"现价 **`{_fmt_px(cur_px, tk)}`**{pct_day_s}{vwap_part} ｜ 距 {sw_key} `{diff_pct:+.2f}%`",
                        f"{_build_compact_linked_line(tk, quote_lookup)}{diag_tail}{inv_note}",
                    ]
                    embed = {
                        "title": title,
                        "description": "\n".join(desc_lines),
                        "color": ev_meta["color"],
                        "footer": {"text": f"支撑阻力哨兵 · {now_hm} {tz_label}"},
                    }
                    if _post_discord_embed(wh_url, embed, username="小豆泥·支撑阻力哨兵", bot_token=bot_tok, channel_id=bot_ch):
                        sr_last_events[ev_key] = now_ts
                        state_dirty = True
                        if has_shared:
                            shared_alert_state.mark(dedupe_key, "SR_SENTINEL")
                        res["sr_sent"].append({
                            "ticker": tk,
                            "level_key": sw_key,
                            "level_name": lv_name,
                            "level_price": sw_px,
                            "event": "SWEEP_RECLAIM",
                            "label": ev_meta["label"],
                            "price": cur_px,
                        })

        sr_states[sr_state_key] = {
            "date": tk_day,
            "levels": lv_map,
            "last_price": round(cur_px, 4),
            "last_events": sr_last_events,
        }

    if state_dirty or state.get("date_et") == day_et:
        _save_json_atomic(st_file, state)

    return res


def _fetch_binance_perp_fast(ticker: str, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    sym = BINANCE_PERP_FAST_MAP.get(ticker)
    if not sym:
        return None
    try:
        url = f"https://fapi.binance.com/fapi/v1/ticker/24hr?symbol={sym}"
        req = urllib.request.Request(url, headers={"User-Agent": "USMarketRadar-FastSentinel/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        px = _safe_float(d.get("lastPrice"))
        if px is None or px <= 0:
            return None
        pct = _safe_float(d.get("priceChangePercent"), 0.0)
        return {"active_price": round(px, 4), "last": round(px, 4), "pct_change": round(float(pct or 0.0), 2), "source": "binance_fapi_fast"}
    except Exception:
        return None


def _fetch_btc_fast(timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """BTC-USD 7x24 极速现价（币安 Spot 优先 ~120ms，失败自动回退 Yahoo v8）。"""
    try:
        url = "https://api.binance.com/api/v3/ticker/24hr?symbol=BTCUSDT"
        req = urllib.request.Request(url, headers={"User-Agent": "USMarketRadar-FastSentinel/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        px = _safe_float(d.get("lastPrice"))
        if px is not None and px > 0:
            pct = _safe_float(d.get("priceChangePercent"), 0.0)
            return {
                "active_price": round(px, 2),
                "last": round(px, 2),
                "pct_change": round(float(pct or 0.0), 2),
                "effective_pct": round(float(pct or 0.0), 2),
                "source": "binance_spot_fast",
            }
    except Exception:
        pass
    return None


def _fetch_xauusd_fast(timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """XAUUSD 伦敦金现货 24H 极速现价（复用免费现货瀑布流，失败回退 Yahoo GC=F）。"""
    try:
        import ml_predictor_5y as _mlp
        q = _mlp.fetch_xauusd_spot_quote(timeout=timeout)
        px = _safe_float((q or {}).get("last") or (q or {}).get("price"))
        if px is not None and px > 0:
            pct = _safe_float((q or {}).get("pct_change"))
            out: Dict[str, Any] = {
                "active_price": round(px, 2),
                "last": round(px, 2),
                "source": "xauusd_spot_fast",
            }
            if pct is not None:
                out["pct_change"] = round(pct, 2)
                out["effective_pct"] = round(pct, 2)
            return out
    except Exception:
        pass
    return None


def _fetch_kospi_naver_fast(timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    """KOSPI 零延迟 Naver Finance 官方实时报价（~150ms，避免 Yahoo ^KS11 15分钟滞后与错昨收）。"""
    try:
        url = "https://polling.finance.naver.com/api/realtime/domestic/index/KOSPI"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        datas = payload.get("datas") if isinstance(payload, dict) else None
        if not isinstance(datas, list) or not datas or not isinstance(datas[0], dict):
            return None
        d0 = datas[0]
        cur_p = _safe_float(str(d0.get("closePriceRaw") or d0.get("closePrice") or "").replace(",", ""))
        if cur_p is None or cur_p <= 0:
            return None
        chg = _safe_float(str(d0.get("compareToPreviousClosePriceRaw") or d0.get("compareToPreviousClosePrice") or "0").replace(",", ""), 0.0) or 0.0
        pct = _safe_float(str(d0.get("fluctuationsRatioRaw") or d0.get("fluctuationsRatio") or "0").replace(",", ""), 0.0) or 0.0
        cmp_obj = d0.get("compareToPreviousPrice") if isinstance(d0.get("compareToPreviousPrice"), dict) else {}
        is_down = str(cmp_obj.get("code") or "") in ("4", "5") or str(cmp_obj.get("name") or "").upper() in ("FALLING", "LOWER_LIMIT")
        if is_down and chg > 0:
            chg = -chg
        if is_down and pct > 0:
            pct = -pct
        prev_c = cur_p - chg
        if prev_c > 0:
            pct = ((cur_p - prev_c) / prev_c) * 100.0
        return {
            "active_price": round(cur_p, 2),
            "last": round(cur_p, 2),
            "prev_close": round(prev_c, 2) if prev_c > 0 else round(cur_p, 2),
            "pct_change": round(pct, 2),
            "effective_pct": round(pct, 2),
            "source": "naver_kospi_fast",
        }
    except Exception:
        return None


def _fetch_yahoo_v8_fast(ticker: str, timeout: float = 3.0) -> Optional[Dict[str, Any]]:
    tk_u = str(ticker or "").strip().upper()
    if tk_u == "KOSPI":
        nv_ks = _fetch_kospi_naver_fast(timeout=timeout)
        if nv_ks:
            return nv_ks
    elif tk_u == "BTC-USD":
        bn_btc = _fetch_btc_fast(timeout=timeout)
        if bn_btc:
            return bn_btc
    elif tk_u == "XAUUSD":
        spot_xau = _fetch_xauusd_fast(timeout=timeout)
        if spot_xau:
            return spot_xau
    yf_sym = "%5EKS11" if tk_u == "KOSPI" else ("GC%3DF" if tk_u == "XAUUSD" else ticker)
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yf_sym}?interval=1m&range=1d"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            d = json.loads(resp.read().decode("utf-8"))
        res0 = ((d.get("chart") or {}).get("result") or [None])[0]
        if not isinstance(res0, dict):
            return None
        meta = res0.get("meta") or {}
        px = _safe_float(meta.get("regularMarketPrice"))
        if px is None or px <= 0:
            return None
        prev_c = _safe_float(meta.get("chartPreviousClose") or meta.get("previousClose"))
        pct = ((px - prev_c) / prev_c * 100.0) if (prev_c and prev_c > 0) else None
        out: Dict[str, Any] = {"active_price": round(px, 4), "last": round(px, 4), "source": "yahoo_v8_fast"}
        if pct is not None:
            out["pct_change"] = round(pct, 2)
            out["effective_pct"] = round(pct, 2)
        return out
    except Exception:
        return None


def fetch_fast_live_quotes(tickers: Tuple[str, ...], timeout: float = 3.0) -> Dict[str, Dict[str, Any]]:
    """
    极速轻量现价拉取（韩盘 3 只 ~0.4s，24H 黄金/BTC ~0.3s，美股 17 只 ~1.0s）：
    - SKHYNIX / SAMSUNG -> 币安 fapi 直连
    - BTC-USD -> 币安 Spot 直连（回退 Yahoo v8）
    - XAUUSD -> 免费伦敦金现货瀑布流（回退 Yahoo GC=F）
    - KOSPI -> Yahoo v8 chart (免 yfinance 慢开销)
    - 美股/ETF -> 币安美股 L1 优先，未命中并发回退 Yahoo v8 chart
    """
    out: Dict[str, Dict[str, Any]] = {}
    tks = [str(t).strip().upper() for t in tickers if t]
    if not tks:
        return out

    bn_perps = [t for t in tks if t in BINANCE_PERP_FAST_MAP]
    special_direct = [t for t in tks if t == "KOSPI" or t in CONTINUOUS_24H_TICKERS]
    us_tks = [t for t in tks if t not in BINANCE_PERP_FAST_MAP and t not in special_direct]

    # 1) 美股优先走 binance_equity_feed (5 线程 ~0.4s)
    us_missed = list(us_tks)
    if us_tks:
        try:
            import binance_equity_feed as _bn_ef
            bn_q, _ = _bn_ef.fetch_binance_equity_quotes(us_tks, max_workers=5, timeout=min(2.5, timeout))
            for k, v in (bn_q or {}).items():
                px = _safe_float(v.get("price"))
                if px and px > 0:
                    rec_bn: Dict[str, Any] = {"active_price": round(px, 4), "last": round(px, 4), "source": "binance_eq_fast"}
                    sp_b = _safe_float(v.get("spread_bps"))
                    if sp_b is not None:
                        rec_bn["spread_bps"] = round(sp_b, 2)
                    out[k] = rec_bn
            us_missed = [t for t in us_tks if t not in out]
        except Exception:
            us_missed = list(us_tks)

    # 2) 并发拉取币安永续 + 黄金/BTC/KOSPI + 美股未命中项
    tasks: List[Tuple[str, Any]] = []
    for t in bn_perps:
        tasks.append((t, _fetch_binance_perp_fast))
    for t in special_direct + us_missed:
        tasks.append((t, _fetch_yahoo_v8_fast))

    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as ex:
            futs = {ex.submit(fn, t, timeout): t for t, fn in tasks}
            for fut in as_completed(futs):
                tk = futs[fut]
                try:
                    q = fut.result()
                    if q and q.get("active_price"):
                        out[tk] = q
                except Exception:
                    pass
    return out


def run_fast_poll_once(dry_run: bool = False, now_et: Optional[datetime] = None) -> Dict[str, Any]:
    """
    15 秒极速快轨单轮检测：
    - 仅拉取当前活跃市场（美股 09:45-15:50 ET / 韩盘 09:15-15:20 KST / 24H 黄金与 BTC）的轻量实时价，
      叠加本地已锁定的蓝带 / S/R 锚点与最新快照，15 秒内极速推送！
    """
    if dry_run:
        os.environ["RADAR_DISABLE_EXTERNAL_ALERTS"] = "1"

    cur_et = now_et or datetime.now(ET_TZ)
    cur_kst = cur_et.astimezone(KST_TZ)
    hm_et = cur_et.hour * 60 + cur_et.minute
    try:
        import us_market_calendar as _umc
        end_min_et = _umc.get_us_market_close_minutes(cur_et.date()) - 10
    except Exception:
        end_min_et = 15 * 60 + 50
    us_open = (cur_et.weekday() < 5) and (9 * 60 + 45 <= hm_et <= end_min_et)

    hm_kst = cur_kst.hour * 60 + cur_kst.minute
    krx_open = (cur_kst.weekday() < 5) and (9 * 60 + 15 <= hm_kst <= 15 * 60 + 20)

    ext_sr_window = "" if us_open else _get_us_ext_sr_window(cur_et)
    active_all: List[str] = ["BTC-USD"]
    if _is_24h_ticker_open("XAUUSD", cur_et):
        active_all.append("XAUUSD")
    if krx_open:
        active_all.extend(["KOSPI", "SKHYNIX", "SAMSUNG"])
    if us_open:
        active_all.extend([t for t in SR_WATCH_TICKERS if t not in KRX_INDEX_TICKERS and t not in CONTINUOUS_24H_TICKERS])
    elif ext_sr_window:
        active_all.extend(sorted(EXT_SR_WATCH_TICKERS))

    forecasts = _load_json(DEFAULT_FORECAST_PATH)
    snap = _load_json(DEFAULT_SNAPSHOT_PATH)
    sr_doc = _load_json(DEFAULT_SR_ANCHORS_PATH)
    base_map = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    merged_quotes: Dict[str, Dict[str, Any]] = {
        str(k).upper(): dict(v) for k, v in base_map.items() if isinstance(v, dict)
    }

    # 拉取当前活跃市场极速实时价并覆盖快照中的旧价格（保留 VWAP / sr_touch_diag / 关联报价）
    live_fast = fetch_fast_live_quotes(tuple(dict.fromkeys(active_all)), timeout=3.0)
    for tk, fq in live_fast.items():
        cur_entry = merged_quotes.setdefault(tk, {})
        cur_entry["active_price"] = fq["active_price"]
        cur_entry["last"] = fq["last"]
        if fq.get("spread_bps") is not None:
            cur_entry["spread_bps"] = fq["spread_bps"]
        if fq.get("pct_change") is not None:
            cur_entry["pct_change"] = fq["pct_change"]
            cur_entry["effective_pct"] = fq["pct_change"]
        elif cur_entry.get("prev_close") and float(cur_entry["prev_close"]) > 0:
            pc = float(cur_entry["prev_close"])
            pct_calc = round((fq["active_price"] - pc) / pc * 100.0, 2)
            cur_entry["pct_change"] = pct_calc
            cur_entry["effective_pct"] = pct_calc

    if us_open:
        eff_sess = "REGULAR"
    elif ext_sr_window == "PRE":
        eff_sess = "PRE_MARKET"
    elif ext_sr_window == "POST":
        eff_sess = "POST_MARKET"
    else:
        eff_sess = str(snap.get("session_code") or "OVERNIGHT")
    res = dispatch_qqq_soxx_band_alerts(
        intraday_forecasts=forecasts,
        macro_data=merged_quotes,
        now_et=cur_et,
        session_code=eff_sess,
        sr_anchors=sr_doc,
        use_wallclock_slot=True,
    )
    return res


def start_fast_sentinel_thread(interval_sec: int = 15) -> bool:
    """在主雷达守护进程内启动 15 秒轻量快轨后台线程（幂等，仅启动一次，零新 systemd 进程）。"""
    global _FAST_THREAD_STARTED
    with _FAST_THREAD_LOCK:
        if _FAST_THREAD_STARTED:
            return False
        _FAST_THREAD_STARTED = True

    step = max(10, int(interval_sec))

    def _loop() -> None:
        print(f"⚡ 启动 #观察大盘 15 秒极速哨兵快轨 (每 {step}s 拉取活跃市场实时价 · 闭市零请求)...")
        time.sleep(5)
        while True:
            t0 = time.perf_counter()
            try:
                res = run_fast_poll_once(dry_run=False)
                if res.get("sent"):
                    print(f"  [⚡15s快轨] 蓝带推送 ({(time.perf_counter()-t0)*1000:.0f}ms): {[x['ticker'] + ':' + x['label'] for x in res['sent']]}")
                if res.get("sr_sent"):
                    print(f"  [⚡15s快轨] 支撑阻力推送 ({(time.perf_counter()-t0)*1000:.0f}ms): {[x['ticker'] + ':' + x['label'] + '(' + x['level_key'] + ')' for x in res['sr_sent']]}")
            except Exception as e:
                print(f"  [!] ⚡15s快轨异常: {e}")
            elapsed = time.perf_counter() - t0
            time.sleep(max(3.0, step - elapsed))

    th = threading.Thread(target=_loop, name="CorridorBandFastSentinel", daemon=True)
    th.start()
    return True


def run_once_from_local_cache(dry_run: bool = False) -> Dict[str, Any]:
    """从本地缓存快照读取数据并运行一次蓝色波动带 + 支撑阻力检测（支持 --dry-run）。"""
    if dry_run:
        os.environ["RADAR_DISABLE_EXTERNAL_ALERTS"] = "1"
    forecasts = _load_json(DEFAULT_FORECAST_PATH)
    snap = _load_json(DEFAULT_SNAPSHOT_PATH)
    sr_doc = _load_json(DEFAULT_SR_ANCHORS_PATH)
    tickers_map = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    res = dispatch_qqq_soxx_band_alerts(
        intraday_forecasts=forecasts,
        macro_data=tickers_map,
        session_code=snap.get("session_code"),
        sr_anchors=sr_doc,
    )
    print(f"[BandSentinel] result: {json.dumps(res, ensure_ascii=False)}")
    return res


def main() -> None:
    parser = argparse.ArgumentParser(description="#观察大盘 蓝色波动带 + 支撑阻力 Discord 极速哨兵")
    parser.add_argument("--once", action="store_true", help="读取本地缓存执行一次检查")
    parser.add_argument("--fast-once", action="store_true", help="拉取活跃市场实时现价执行一次极速检查")
    parser.add_argument("--daemon", action="store_true", help="常驻轮询模式（默认每 15 秒检查一次）")
    parser.add_argument("--interval", type=int, default=15, help="常驻模式轮询间隔秒数")
    parser.add_argument("--dry-run", action="store_true", help="干跑测试，不发送真实 Discord 请求")
    args = parser.parse_args()

    if args.daemon:
        print(f"🚀 启动 #观察大盘 极速哨兵常驻巡检 (每 {max(10, int(args.interval))}s)...")
        while True:
            try:
                res = run_fast_poll_once(dry_run=args.dry_run)
                if res.get("sent") or res.get("sr_sent"):
                    print(f"[FastSentinel] pushed: {json.dumps(res, ensure_ascii=False)}")
                time.sleep(max(10, int(args.interval)))
            except KeyboardInterrupt:
                print("\n[BandSentinel] 已手动停止。")
                break
            except Exception as e:
                print(f"[!] 轮询异常: {e}")
                time.sleep(10)
    elif args.fast_once:
        t0 = time.perf_counter()
        res = run_fast_poll_once(dry_run=args.dry_run)
        print(f"[FastSentinel] elapsed={(time.perf_counter()-t0)*1000:.0f}ms result={json.dumps(res, ensure_ascii=False)}")
    else:
        run_once_from_local_cache(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
