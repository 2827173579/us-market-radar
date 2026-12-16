# -*- coding: utf-8 -*-
"""
ZenoView (芝诺视界) — 每日《ZenoView 盘前作战图》生成器 (Phase 04A)

职责：
1. 聚合核心 9 标（QQQ / NVDA / MU / AMD / MRVL / SNDK / SOXL / SOXS / SKHYNIX）的
   日K + 15m 结构、做多/做空猎杀区、止损防线、日分共振位与宏观红黄绿灯；
2. 提供只读 HTTP API (`GET /api/premarket_brief`) 的 10 分钟磁盘/内存缓存；
3. 提供美东 08:30（周一至周五）定时推送到 Discord `#豆泥量化策略` 的防重复调度与 Embed 渲染，
   以及 `/brief` 斜杠命令即时查看。

绝不修改任何主雷达账本或交易逻辑。
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
DEFAULT_BRIEF_CACHE_PATH = os.path.join(DEFAULT_CACHE_DIR, "zenoview_premarket_brief.json")
DEFAULT_BRIEF_STATE_PATH = os.path.join(DEFAULT_CACHE_DIR, "zenoview_premarket_brief_state.json")
DEFAULT_API_BASE = "http://127.0.0.1:8789"
DEFAULT_BRIEF_CHANNEL_ID = 1569504500493062154  # #豆泥量化策略-每天四次-盘前盘中盘后夜盘

DEFAULT_BRIEF_SYMBOLS: Tuple[str, ...] = (
    "QQQ",
    "NVDA",
    "MU",
    "AMD",
    "MRVL",
    "SNDK",
    "SOXL",
    "SOXS",
    "SKHYNIX",
)

BRIEF_CACHE_TTL_SEC = 600
ET_TZ = ZoneInfo("America/New_York")
KST_TZ = ZoneInfo("Asia/Seoul")


def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _safe_float(v: Any, digits: int = 2) -> Optional[float]:
    if v is None or isinstance(v, bool):
        return None
    try:
        fv = float(v)
        if fv != fv:
            return None
        return round(fv, digits)
    except Exception:
        return None


def _fmt_px(v: Optional[float]) -> str:
    if v is None:
        return "--"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    if abs(v) >= 10:
        return f"{v:.2f}"
    return f"{v:.3f}"


def _read_macro_context(cache_dir: str = DEFAULT_CACHE_DIR) -> Dict[str, Any]:
    """严格只读本地 zenoview_dashboard.json 提取红黄绿灯、VIX 与宏观提示。"""
    out: Dict[str, Any] = {
        "light": "amber",
        "light_cn": "黄灯 · 精选结构",
        "banner_text": "美股盘前结构观察，严守多空猎杀区与止损防线",
        "action_advice": "不追高杀跌，优先等待回踩 S1/做多猎杀区或反抽 R1/做空猎杀区再执行。",
        "vix": None,
        "session_code": "PREMARKET",
        "updated_at": "",
    }
    dash_path = os.path.join(cache_dir, "zenoview_dashboard.json")
    if not os.path.exists(dash_path):
        return out
    try:
        with open(dash_path, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if not isinstance(doc, dict):
            return out
        stance = doc.get("stance") if isinstance(doc.get("stance"), dict) else {}
        light = str(stance.get("light") or "amber").lower()
        if light not in ("green", "amber", "red"):
            light = "amber"
        out["light"] = light
        out["light_cn"] = (
            "🟢 绿灯 · 顺势进攻"
            if light == "green"
            else ("🔴 红灯 · 防守优先" if light == "red" else "🟡 黄灯 · 精选结构")
        )
        if stance.get("banner_text"):
            out["banner_text"] = str(stance["banner_text"])
        if stance.get("action_advice"):
            out["action_advice"] = str(stance["action_advice"])
        if doc.get("session_code"):
            out["session_code"] = str(doc["session_code"])
        if doc.get("updated_at") or doc.get("generated_at_et"):
            out["updated_at"] = str(doc.get("generated_at_et") or doc.get("updated_at") or "")
        macro = doc.get("macro") if isinstance(doc.get("macro"), dict) else {}
        vix_v = _safe_float(macro.get("vix") or stance.get("vix"), 2)
        if vix_v is not None:
            out["vix"] = vix_v
    except Exception:
        pass
    return out


def _http_chart_fetcher(api_base: str = DEFAULT_API_BASE) -> Callable[[str, str, bool], Optional[Dict[str, Any]]]:
    base = api_base.rstrip("/")

    def _fetch(symbol: str, tf: str, extended: bool) -> Optional[Dict[str, Any]]:
        url = f"{base}/api/chart?symbol={symbol}&tf={tf}" + ("&ext=1" if extended else "")
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ZenoViewBrief/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                if int(getattr(resp, "status", 200)) != 200:
                    return None
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    return _fetch


def _classify_symbol_brief(
    symbol: str,
    daily_doc: Optional[Dict[str, Any]],
    intraday_doc: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    doc_primary = intraday_doc if (isinstance(intraday_doc, dict) and intraday_doc.get("bars")) else daily_doc
    bars = (doc_primary or {}).get("bars") or []
    daily_bars = (daily_doc or {}).get("bars") or []
    price = _safe_float(bars[-1].get("close"), 4) if bars else None

    change_pct: Optional[float] = None
    if len(daily_bars) >= 2 and price is not None:
        prev_c = _safe_float(daily_bars[-2].get("close"), 4)
        if prev_c and prev_c > 0:
            change_pct = round((price - prev_c) / prev_c * 100.0, 2)

    sr_15m = (intraday_doc or {}).get("sr_ladder") if isinstance((intraday_doc or {}).get("sr_ladder"), dict) else {}
    sr_1d = (daily_doc or {}).get("sr_ladder") if isinstance((daily_doc or {}).get("sr_ladder"), dict) else {}
    sr = sr_15m if sr_15m else sr_1d

    s1 = _safe_float(sr.get("s1"), 4)
    r1 = _safe_float(sr.get("r1"), 4)
    sl = _safe_float(sr.get("sl"), 4)
    short_sl = _safe_float(sr.get("short_sl"), 4)
    hz_raw = sr.get("hunt_zone")
    shz_raw = sr.get("short_hunt_zone")
    hunt_zone = (
        [_safe_float(hz_raw[0], 4), _safe_float(hz_raw[1], 4)]
        if isinstance(hz_raw, list) and len(hz_raw) == 2
        else None
    )
    short_hunt_zone = (
        [_safe_float(shz_raw[0], 4), _safe_float(shz_raw[1], 4)]
        if isinstance(shz_raw, list) and len(shz_raw) == 2
        else None
    )

    # 趋势倾向：基于日K收盘与 MA20/MA50（或 15m 结构）
    bias = "neutral"
    bias_cn = "震荡整理"
    if daily_bars and len(daily_bars) >= 20:
        closes = [float(b.get("close") or 0) for b in daily_bars[-50:] if b.get("close")]
        if len(closes) >= 20:
            ma20 = sum(closes[-20:]) / 20.0
            ma50 = sum(closes) / len(closes)
            last_c = price if price is not None else closes[-1]
            if last_c > ma20 and ma20 >= ma50 * 0.995:
                bias = "bull"
                bias_cn = "多头趋势"
            elif last_c < ma20 and ma20 <= ma50 * 1.005:
                bias = "bear"
                bias_cn = "空头承压"
            else:
                bias = "neutral"
                bias_cn = "多空博弈"

    confluences_raw = (intraday_doc or {}).get("sr_confluence")
    confluences = confluences_raw if isinstance(confluences_raw, list) else []

    in_long_hunt = bool(
        price is not None
        and hunt_zone
        and hunt_zone[0] is not None
        and hunt_zone[1] is not None
        and hunt_zone[0] * 0.997 <= price <= hunt_zone[1] * 1.003
    )
    in_short_hunt = bool(
        price is not None
        and short_hunt_zone
        and short_hunt_zone[0] is not None
        and short_hunt_zone[1] is not None
        and short_hunt_zone[0] * 0.997 <= price <= short_hunt_zone[1] * 1.003
    )

    if confluences:
        c0 = confluences[0]
        side_cn = "支撑" if c0.get("side") == "support" else "压力"
        cf_px = _safe_float(c0.get("daily_level") or c0.get("daily_price"), 2)
        action_hint = f"⚡ 日K×15m {side_cn}共振 ({_fmt_px(cf_px)})，重点观察反应"
    elif in_long_hunt:
        action_hint = f"🟢 已入做多猎杀区，企稳低吸 · 止损 {_fmt_px(sl)}"
    elif in_short_hunt:
        action_hint = f"🔴 已入做空猎杀区，防冲高遇阻 · 空头止损 {_fmt_px(short_sl)}"
    elif bias == "bull":
        action_hint = f"顺势回踩 {_fmt_px(s1)} 附近观察低吸，突破看 {_fmt_px(r1)}"
    elif bias == "bear":
        action_hint = f"弱势反抽 {_fmt_px(r1)} 承压优先防守，下方看 {_fmt_px(s1)}"
    else:
        action_hint = f"区间高抛低吸：支撑 {_fmt_px(s1)} / 压力 {_fmt_px(r1)}"

    meta = (doc_primary or {}).get("meta") if isinstance((doc_primary or {}).get("meta"), dict) else {}
    live_feed = (doc_primary or {}).get("live_feed") if isinstance((doc_primary or {}).get("live_feed"), dict) else {}
    return {
        "symbol": symbol,
        "ok": price is not None,
        "price": price,
        "change_pct": change_pct,
        "bias": bias,
        "bias_cn": bias_cn,
        "s1": s1,
        "r1": r1,
        "sl": sl,
        "short_sl": short_sl,
        "hunt_zone": hunt_zone,
        "short_hunt_zone": short_hunt_zone,
        "in_long_hunt": in_long_hunt,
        "in_short_hunt": in_short_hunt,
        "confluences": confluences[:2],
        "action_hint": action_hint,
        "source": str(live_feed.get("source") or meta.get("source") or ""),
        "overnight_live": bool(live_feed.get("realtime") or meta.get("overnight_live")),
        "daily_s1": _safe_float(sr_1d.get("s1"), 4),
        "daily_r1": _safe_float(sr_1d.get("r1"), 4),
    }


def build_premarket_brief(
    *,
    symbols: Sequence[str] = DEFAULT_BRIEF_SYMBOLS,
    chart_fetcher: Optional[Callable[[str, str, bool], Optional[Dict[str, Any]]]] = None,
    cache_dir: str = DEFAULT_CACHE_DIR,
    api_base: str = DEFAULT_API_BASE,
) -> Dict[str, Any]:
    fetcher = chart_fetcher or _http_chart_fetcher(api_base=api_base)
    now_utc = datetime.now(timezone.utc)
    now_et = now_utc.astimezone(ET_TZ)
    now_kst = now_utc.astimezone(KST_TZ)

    macro = _read_macro_context(cache_dir=cache_dir)
    items: List[Dict[str, Any]] = []
    resonance_highlights: List[Dict[str, Any]] = []
    long_hunt_hits: List[str] = []
    short_hunt_hits: List[str] = []

    for sym in symbols:
        sym_u = str(sym or "").strip().upper()
        if not sym_u:
            continue
        daily_doc = fetcher(sym_u, "1d", False)
        intraday_doc = fetcher(sym_u, "15m", True)
        row = _classify_symbol_brief(sym_u, daily_doc, intraday_doc)
        items.append(row)
        if row.get("in_long_hunt"):
            long_hunt_hits.append(sym_u)
        if row.get("in_short_hunt"):
            short_hunt_hits.append(sym_u)
        for cf in row.get("confluences") or []:
            resonance_highlights.append(
                {
                    "symbol": sym_u,
                    "price": row.get("price"),
                    "side": cf.get("side"),
                    "daily_key": cf.get("daily_key"),
                    "intraday_key": cf.get("intraday_key"),
                    "zone": cf.get("zone"),
                    "diff_pct": cf.get("diff_pct"),
                }
            )

    bull_cnt = sum(1 for x in items if x.get("bias") == "bull")
    bear_cnt = sum(1 for x in items if x.get("bias") == "bear")
    neutral_cnt = len(items) - bull_cnt - bear_cnt

    return {
        "ok": True,
        "title": f"ZenoView 盘前作战图 · {now_et.strftime('%Y-%m-%d')}",
        "et_date": now_et.strftime("%Y-%m-%d"),
        "generated_at_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_et": now_et.strftime("%Y-%m-%d %H:%M ET"),
        "generated_at_kst": now_kst.strftime("%m-%d %H:%M KST"),
        "macro": macro,
        "summary": {
            "total": len(items),
            "bull_count": bull_cnt,
            "neutral_count": neutral_cnt,
            "bear_count": bear_cnt,
            "long_hunt_hits": long_hunt_hits,
            "short_hunt_hits": short_hunt_hits,
            "resonance_count": len(resonance_highlights),
        },
        "resonance_highlights": resonance_highlights[:6],
        "items": items,
        "disclaimer": "纯公开量化结构监测，不构成投资建议。",
    }


def format_premarket_brief_discord_embed(brief: Dict[str, Any]) -> Dict[str, Any]:
    """将盘前作战图渲染为 Discord Embed dict。"""
    macro = brief.get("macro") if isinstance(brief.get("macro"), dict) else {}
    light = str(macro.get("light") or "amber").lower()
    color = 0x10B981 if light == "green" else (0xEF4444 if light == "red" else 0xF59E0B)
    summary = brief.get("summary") if isinstance(brief.get("summary"), dict) else {}
    vix_txt = f" · VIX `{macro['vix']}`" if macro.get("vix") is not None else ""

    desc_lines = [
        f"**宏观灯态**：{macro.get('light_cn', '🟡 黄灯 · 精选结构')}{vix_txt}",
        f"**作战指引**：{macro.get('banner_text', '')}",
        f"**核心池倾向**：🟢偏多 `{summary.get('bull_count', 0)}` · 🟡震荡 `{summary.get('neutral_count', 0)}` · 🔴偏空 `{summary.get('bear_count', 0)}`",
    ]
    if summary.get("long_hunt_hits"):
        desc_lines.append(f"🟢 **已触及做多猎杀区**：`{', '.join(summary['long_hunt_hits'])}`")
    if summary.get("short_hunt_hits"):
        desc_lines.append(f"🔴 **已触及做空猎杀区**：`{', '.join(summary['short_hunt_hits'])}`")

    res_hi = brief.get("resonance_highlights") or []
    if res_hi:
        res_strs = []
        for r in res_hi[:4]:
            side_icon = "🟢支撑" if r.get("side") == "support" else "🔴压力"
            z = r.get("zone") or []
            z_txt = f"{_fmt_px(_safe_float(z[0], 2))}–{_fmt_px(_safe_float(z[1], 2))}" if len(z) == 2 else "--"
            res_strs.append(f"`{r['symbol']}` {side_icon} {z_txt} (差{r.get('diff_pct')}%)")
        desc_lines.append("⚡ **日K×15m 共振位**：" + " ｜ ".join(res_strs))

    fields: List[Dict[str, Any]] = []
    for item in (brief.get("items") or [])[:9]:
        sym = item.get("symbol", "")
        px = _fmt_px(_safe_float(item.get("price"), 2))
        chg = item.get("change_pct")
        chg_txt = f" ({chg:+.2f}%)" if isinstance(chg, (int, float)) else ""
        b_icon = "🟢" if item.get("bias") == "bull" else ("🔴" if item.get("bias") == "bear" else "🟡")
        hz = item.get("hunt_zone")
        shz = item.get("short_hunt_zone")
        hz_txt = (
            f"{_fmt_px(_safe_float(hz[0], 2))}–{_fmt_px(_safe_float(hz[1], 2))}"
            if isinstance(hz, list) and len(hz) == 2 and hz[0] is not None
            else _fmt_px(_safe_float(item.get("s1"), 2))
        )
        shz_txt = (
            f"{_fmt_px(_safe_float(shz[0], 2))}–{_fmt_px(_safe_float(shz[1], 2))}"
            if isinstance(shz, list) and len(shz) == 2 and shz[0] is not None
            else _fmt_px(_safe_float(item.get("r1"), 2))
        )
        live_tag = " · 🌙24H" if item.get("overnight_live") else ""
        fields.append(
            {
                "name": f"{b_icon} {sym}  ${px}{chg_txt}{live_tag}",
                "value": (
                    f"多猎杀 `{hz_txt}` (SL `{_fmt_px(_safe_float(item.get('sl'), 2))}`)\n"
                    f"空猎杀 `{shz_txt}` (SL `{_fmt_px(_safe_float(item.get('short_sl'), 2))}`)\n"
                    f"{item.get('action_hint', '')}"
                ),
                "inline": True,
            }
        )

    return {
        "title": f"🗺️ {brief.get('title', 'ZenoView 盘前作战图')}",
        "url": "https://zenoview.app",
        "description": "\n".join(desc_lines),
        "color": color,
        "fields": fields,
        "footer": {
            "text": f"ZenoView 芝诺视界 · {brief.get('generated_at_et', '')} ({brief.get('generated_at_kst', '')}) · 仅供参考"
        },
        "timestamp": brief.get("generated_at_utc") or datetime.now(timezone.utc).isoformat(),
    }


def should_send_scheduled_brief(
    now_utc: Optional[datetime] = None,
    state_path: str = DEFAULT_BRIEF_STATE_PATH,
) -> Tuple[bool, str]:
    """
    美东周一至周五 08:30–08:55 ET 窗口内，每个交易日仅返回一次 True。
    """
    dt_utc = now_utc or datetime.now(timezone.utc)
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    dt_et = dt_utc.astimezone(ET_TZ)
    et_date = dt_et.strftime("%Y-%m-%d")

    if dt_et.weekday() >= 5:
        return False, et_date
    mins = dt_et.hour * 60 + dt_et.minute
    if not (8 * 60 + 30 <= mins <= 8 * 60 + 55):
        return False, et_date

    last_sent = ""
    if os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                st = json.load(f)
            last_sent = str((st or {}).get("last_sent_et_date") or "")
        except Exception:
            last_sent = ""
    if last_sent == et_date:
        return False, et_date
    return True, et_date


def mark_scheduled_brief_sent(et_date: str, state_path: str = DEFAULT_BRIEF_STATE_PATH) -> None:
    _atomic_write_json(
        state_path,
        {
            "last_sent_et_date": et_date,
            "sent_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )


class PremarketBriefService:
    """线程安全的盘前作战图缓存服务（供 zenoview_readonly_server 直接调用）。"""

    def __init__(
        self,
        cache_dir: str = DEFAULT_CACHE_DIR,
        chart_fetcher: Optional[Callable[[str, str, bool], Optional[Dict[str, Any]]]] = None,
        ttl_sec: int = BRIEF_CACHE_TTL_SEC,
    ) -> None:
        self.cache_dir = cache_dir
        self.cache_path = os.path.join(cache_dir, "zenoview_premarket_brief.json")
        self.chart_fetcher = chart_fetcher
        self.ttl_sec = max(60, int(ttl_sec))
        self._lock = threading.Lock()
        self._cached_ts: float = 0.0
        self._cached_bytes: Optional[bytes] = None

    def get_brief_bytes(self, force: bool = False) -> Tuple[int, bytes]:
        now = time.time()
        with self._lock:
            if not force and self._cached_bytes is not None and (now - self._cached_ts) < self.ttl_sec:
                return 200, self._cached_bytes
            if not force and self._cached_bytes is None and os.path.exists(self.cache_path):
                try:
                    age = now - os.stat(self.cache_path).st_mtime
                    if age < self.ttl_sec:
                        with open(self.cache_path, "rb") as f:
                            raw = f.read()
                        self._cached_bytes = raw
                        self._cached_ts = now - age
                        return 200, raw
                except Exception:
                    pass

        brief = build_premarket_brief(
            chart_fetcher=self.chart_fetcher,
            cache_dir=self.cache_dir,
        )
        encoded = json.dumps(brief, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            _atomic_write_json(self.cache_path, brief)
        except Exception:
            pass
        with self._lock:
            self._cached_bytes = encoded
            self._cached_ts = time.time()
        return 200, encoded
