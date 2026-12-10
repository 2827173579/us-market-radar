# -*- coding: utf-8 -*-
"""
Discord 防御因子与普跌预警统一数据源与极简卡片格式化器 (discord_defensive_formatter.py)

职责：
1. 同源优先请求本机只读 API http://127.0.0.1:8789/api/macro_pulse（1.5s 超时，零外部网络开销），
   确保 Discord /def 指令、主动推送与 https://zenoview.app 展示的动态 S2/S1/R1/R2、
   日内极值拐头与系统性普跌状态 100% 同源一致；若 8789 不可达则静默回退直接复用本地
   zenoview_macro_risk.MacroRiskEngine；
2. 构造手机端一屏读完的极简 Discord Embed 卡片（<= 4 行正文 + 1 行攻防摘要，零裸 `---`）。
"""

from __future__ import annotations

import json
import math
import os
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from zenoview_macro_risk import MacroRiskEngine

try:
    import zoneinfo
    ET_TZ = zoneinfo.ZoneInfo("America/New_York")
except Exception:
    ET_TZ = timezone(timedelta(hours=-5))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
DEFAULT_MACRO_API_URL = "http://127.0.0.1:8789/api/macro_pulse"
DEFAULT_API_TIMEOUT_SEC = 1.5

_ENGINE_LOCK = threading.Lock()
_LOCAL_ENGINES: Dict[str, MacroRiskEngine] = {}

_REGIME_SHORT_LABELS: Dict[str, str] = {
    "RESISTANCE_PULLBACK": "遇阻降级 ↓",
    "EXTREME_RESISTANCE": "冲顶R2 ↑",
    "RESISTANCE_ACCEL": "避险加速 ↑",
    "SUPPORT_REBOUND": "触撑反抽 ↗",
    "EXTREME_SUPPORT": "触极值S2 ↘",
    "NEUTRAL": "多空均衡",
    "UNAVAILABLE": "样本不足",
}

_SESSION_CN_MAP: Dict[str, str] = {
    "REGULAR": "常规盘中",
    "RTH": "常规盘中",
    "INTRADAY": "常规盘中",
    "PRE_MARKET": "盘前参考",
    "PRE": "盘前参考",
    "PREMARKET": "盘前参考",
    "POST_MARKET": "盘后参考",
    "AFTER_HOURS": "盘后参考",
    "POST": "盘后参考",
    "AFTERHOURS": "盘后参考",
    "OVERNIGHT": "官方夜盘",
    "OVERNIGHT_23X5": "官方夜盘 23/5",
    "WEEKEND": "周末休市",
    "WEEKEND_CLOSED": "周末休市",
    "HOLIDAY": "节假日休市",
}


def _finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except Exception:
        return None


def _get_local_engine(cache_dir: str) -> MacroRiskEngine:
    key = os.path.realpath(cache_dir or DEFAULT_CACHE_DIR)
    with _ENGINE_LOCK:
        eng = _LOCAL_ENGINES.get(key)
        if eng is None:
            eng = MacroRiskEngine(key)
            _LOCAL_ENGINES[key] = eng
        return eng


def _read_json_safe(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _default_http_get(url: str, timeout: float) -> Tuple[int, str]:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        body = resp.read().decode("utf-8", errors="replace")
        return status, body


def fetch_unified_macro_risk(
    api_url: str = DEFAULT_MACRO_API_URL,
    timeout: float = DEFAULT_API_TIMEOUT_SEC,
    cache_dir: Optional[str] = None,
    http_get_fn: Optional[Callable[[str, float], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """
    同源优先获取宏观风控状态：
    1. 优先请求本机 8789 `/api/macro_pulse`（timeout=1.5s），与 Web 终端保持 100% 同源；
    2. 若 8789 不可达或尚未就绪，静默回退读取本地 cache_dir 文件并通过 MacroRiskEngine 计算。
    """
    getter = http_get_fn or _default_http_get
    if api_url:
        try:
            status, body = getter(api_url, timeout)
            if int(status) == 200 and body:
                doc = json.loads(body)
                if (
                    isinstance(doc, dict)
                    and doc.get("available")
                    and isinstance(doc.get("defensive_factor"), dict)
                ):
                    return {
                        "available": True,
                        "source": "api_8789",
                        "updated_at_et": str(doc.get("updated_at_et") or ""),
                        "session_code": str(doc.get("session_code") or "REGULAR"),
                        "session_name": str(doc.get("session_name") or ""),
                        "defensive_factor": doc["defensive_factor"],
                        "broad_selloff": doc.get("broad_selloff") if isinstance(doc.get("broad_selloff"), dict) else {},
                    }
        except Exception:
            pass

    c_root = cache_dir or DEFAULT_CACHE_DIR
    snap_doc = _read_json_safe(os.path.join(c_root, "latest_radar_snapshot.json"))
    live_doc = _read_json_safe(os.path.join(c_root, "live_quotes.json"))
    vix_doc = _read_json_safe(os.path.join(c_root, "vix_regime_cache.json"))

    if not snap_doc and not live_doc:
        return {
            "available": False,
            "source": "unavailable",
            "updated_at_et": "",
            "session_code": "REGULAR",
            "session_name": "",
            "defensive_factor": {},
            "broad_selloff": {},
        }

    engine = _get_local_engine(c_root)
    risk = engine.compute(snap_doc=snap_doc, live_doc=live_doc, vix_doc=vix_doc)
    return {
        "available": True,
        "source": "local_fallback",
        "updated_at_et": str(live_doc.get("updated_et") or snap_doc.get("updated_at_et") or ""),
        "session_code": str(live_doc.get("session") or snap_doc.get("session_code") or "REGULAR"),
        "session_name": str(snap_doc.get("session_name") or ""),
        "defensive_factor": risk.get("defensive_factor") or {},
        "broad_selloff": risk.get("broad_selloff") or {},
    }


def _top_components_str(items: Any, limit: int = 2) -> str:
    if not isinstance(items, list) or not items:
        return "暂无明细"
    valid: List[Tuple[str, float]] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip()
        pct = _finite_float(row.get("pct"))
        if sym and pct is not None:
            valid.append((sym, pct))
    if not valid:
        return "暂无明细"
    valid.sort(key=lambda kv: abs(kv[1]), reverse=True)
    return " · ".join(f"{sym} {pct:+.1f}%" for sym, pct in valid[:limit])


def _normalize_et_footer(updated_at_et: Optional[str], session_code: str, session_name: str) -> str:
    raw_t = str(updated_at_et or "").strip()
    if raw_t.endswith(" ET"):
        raw_t = raw_t[:-3].strip()
    if not raw_t:
        raw_t = datetime.now(ET_TZ).strftime("%Y-%m-%d %H:%M:%S")
    sess_u = str(session_code or "REGULAR").strip().upper()
    sess_cn = _SESSION_CN_MAP.get(sess_u) or str(session_name or "").strip() or sess_u
    return f"{raw_t} ET · {sess_cn} · ZenoView · 芝诺视界"


def build_defensive_discord_embed(
    payload: Optional[Dict[str, Any]],
    update_time_str: Optional[str] = None,
) -> Dict[str, Any]:
    """
    构建 Discord `/def` 指令与 `#防御因子背离百分比` 频道共用的极简 4 行 Embed 卡片。
    严禁输出裸 `---`，保证 discord.Embed.from_dict 可无损解析、手机一屏读完。
    """
    doc = payload if isinstance(payload, dict) else {}
    df = doc.get("defensive_factor") if isinstance(doc.get("defensive_factor"), dict) else {}
    selloff = doc.get("broad_selloff") if isinstance(doc.get("broad_selloff"), dict) else {}

    session_code = str(df.get("session_code") or doc.get("session_code") or "REGULAR").strip().upper()
    session_name = str(doc.get("session_name") or "")
    et_str = update_time_str or doc.get("updated_at_et") or df.get("et_date") or ""
    footer_text = _normalize_et_footer(et_str, session_code, session_name)
    ts_iso = datetime.now(timezone.utc).isoformat()

    score_pp = _finite_float(df.get("score_pp"))
    if not df.get("available") or score_pp is None:
        hint = str(df.get("action_hint") or "等待实时行情快照刷新后自动恢复")
        return {
            "title": "🛡️ 防御因子 · 暂缺（等待实时数据）",
            "description": f"**状态提示**：{hint}",
            "color": 0x64748B,
            "timestamp": ts_iso,
            "footer": {"text": footer_text},
        }

    regime = str(df.get("regime") or "NEUTRAL").strip().upper()
    severity = str(df.get("severity") or "neutral").strip().lower()
    direction = str(df.get("direction") or "flat").strip().lower()
    short_label = _REGIME_SHORT_LABELS.get(regime, "监测中")
    selloff_level = str(selloff.get("level") or "NONE").strip().upper()

    if selloff_level == "SEVERE" or severity == "danger":
        color = 0xEF4444
    elif severity == "warning":
        color = 0xF59E0B
    elif severity == "overheated":
        color = 0x0EA5E9
    else:
        color = 0x64748B

    hi = _finite_float(df.get("day_high"))
    lo = _finite_float(df.get("day_low"))
    from_hi = _finite_float(df.get("from_high_pp"))
    from_lo = _finite_float(df.get("from_low_pp"))

    lines: List[str] = []
    # Line 1: 日内区间
    if hi is not None and lo is not None:
        if (score_pp >= 0.0 or direction == "pullback") and from_hi is not None:
            delta_tag = f"距高 `{from_hi:+.2f}%p`"
        elif from_lo is not None:
            delta_tag = f"距低 `{from_lo:+.2f}%p`"
        else:
            delta_tag = ""
        suffix = f"（{delta_tag}）" if delta_tag else ""
        lines.append(f"**日内区间**：高 `{hi:+.2f}%p` / 低 `{lo:+.2f}%p`{suffix}")
    else:
        lines.append("**日内区间**：待开盘走势积累极值")

    # Line 2: 今日动态撑压
    s2 = _finite_float(df.get("s2"))
    s1 = _finite_float(df.get("s1"))
    r1 = _finite_float(df.get("r1"))
    r2 = _finite_float(df.get("r2"))
    vix_scale = _finite_float(df.get("vix_scale"))
    if None not in (s2, s1, r1, r2):
        scale_str = f"（VIX×{vix_scale:.2f}）" if vix_scale is not None else ""
        lines.append(
            f"**今日动态撑压**：`S2 {s2:+.1f}%`｜`S1 {s1:+.1f}%`｜`R1 {r1:+.1f}%`｜`R2 {r2:+.1f}%`{scale_str}"
        )

    # Line 3: 实战提示
    action_hint = str(df.get("action_hint") or "多空均衡 · 专注个股结构与撑压位").strip()
    lines.append(f"**实战提示**：{action_hint}")

    # Line 4 (Optional): 普跌动态附注（NONE 时完全隐藏）
    if selloff_level != "NONE":
        td_cnt = int(selloff.get("trad_down_count") or 0)
        td_tot = int(selloff.get("trad_total") or 7)
        td_med = _finite_float(selloff.get("trad_median_pct"))
        tk_med = _finite_float(selloff.get("tech_median_pct"))
        td_med_v = td_med if td_med is not None else 0.0
        tk_med_v = tk_med if tk_med is not None else 0.0
        if selloff_level == "SEVERE":
            lines.append(
                f"🚨 **系统性普跌**：传统 {td_cnt}/{td_tot} 中位 `{td_med_v:+.2f}%` · 科技 `{tk_med_v:+.2f}%`（双大盘在 VWAP 下，S1/S2 易击穿禁抄底）"
            )
        elif selloff_level == "RECOVERING":
            lines.append(
                f"🟡 **普跌暂缓 · 低开修复中**：传统 {td_cnt}/{td_tot} 中位 `{td_med_v:+.2f}%` · 科技 `{tk_med_v:+.2f}%`（关注右侧企稳）"
            )
        elif selloff_level == "MODERATE":
            lines.append(
                f"🟡 **市场偏弱**：传统 {td_cnt}/{td_tot} 跌（中位 `{td_med_v:+.2f}%`），提高买点门槛"
            )

    def_mean = _finite_float(df.get("def_mean_pp"))
    off_mean = _finite_float(df.get("off_mean_pp"))
    def_m_str = f"{def_mean:+.2f}%" if def_mean is not None else "--"
    off_m_str = f"{off_mean:+.2f}%" if off_mean is not None else "--"
    top2_def = _top_components_str(df.get("def_components"), limit=2)
    top2_off = _top_components_str(df.get("off_components"), limit=2)

    return {
        "title": f"🛡️ 防御因子 · {score_pp:+.2f}%p（{short_label}）",
        "description": "\n".join(lines),
        "color": color,
        "fields": [
            {
                "name": "攻防摘要",
                "value": f"防御 `{def_m_str}`（{top2_def}）｜进攻 `{off_m_str}`（{top2_off}）",
                "inline": False,
            }
        ],
        "timestamp": ts_iso,
        "footer": {"text": footer_text},
    }
