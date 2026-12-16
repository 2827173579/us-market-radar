# -*- coding: utf-8 -*-
"""
ZenoView 日K × 分钟级撑压共振监控引擎 (zenoview_resonance_monitor.py)

职责与 5 层防刷屏硬护栏：
1. 严格周期与重合度：仅监控 5m / 15m × 日K（剔除 1m 噪音），价差 <= 0.50% 才判定有效共振；
2. 现价贴近门控：实时价格需打入共振区或距边缘 <= 0.35%；
3. 边沿触发 + 迟滞锁：触发后锁定，需价格远离共振区 >= 0.80% 才重新上膛；
4. 强冷却 + 同波合并 + 时段隔离：
   - 单票同方向 4 小时冷却，单票每日最多 2 条；
   - 15 分钟全局合并窗口：同波急跌/急拉多标的共振合并为 1 张汇总卡；
   - 美股 6 只（MU/QQQ/NVDA/AMD/MRVL/SNDK）仅美东 08:00–16:00 ET 工作日生效；
   - 夜盘 24H 池（SOXL/SOXS/SKHYNIX）全天含夜盘生效（非美股时段自动切换币安 24H 永续 K 线）；
5. Discord `/resonance` 遥控：随时查看池子、增删标的、一键静音、干跑体检。
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

from zenoview_v2_engine import compute_sr_confluence, compute_sr_ladder

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
DEFAULT_CONFIG_PATH = os.path.join(DATA_CACHE_DIR, "zenoview_resonance_config.json")
DEFAULT_STATE_PATH = os.path.join(DATA_CACHE_DIR, "zenoview_resonance_state.json")

ET_TZ = ZoneInfo("America/New_York")
BJT_TZ = ZoneInfo("Asia/Shanghai")

DEFAULT_RTH_SYMBOLS = ["MU", "QQQ", "NVDA", "AMD", "MRVL", "SNDK"]
DEFAULT_ALWAYS_ON_SYMBOLS = ["SOXL", "SOXS", "SKHYNIX"]
DEFAULT_TARGET_CHANNEL_IDS = [
    1569504500493062154,  # #豆泥量化策略-每天四次-盘前盘中盘后夜盘
    1569503977027014749,  # #聊天室
]

BINANCE_PERP_MAP = {
    "SOXL": "SOXLUSDT",
    "SOXS": "SOXSUSDT",
    "SKHYNIX": "SKHYNIXUSDT",
    "SAMSUNG": "SAMSUNGUSDT",
}

SYMBOL_RE = re.compile(r"^[A-Z0-9.\-]{1,12}$")


def default_resonance_config() -> Dict[str, Any]:
    return {
        "enabled": True,
        "rth_symbols": list(DEFAULT_RTH_SYMBOLS),
        "always_on_symbols": list(DEFAULT_ALWAYS_ON_SYMBOLS),
        "target_channel_ids": list(DEFAULT_TARGET_CHANNEL_IDS),
        "tol_pct": 0.50,
        "near_price_pct": 0.35,
        "hysteresis_escape_pct": 0.80,
        "cooldown_sec": 4 * 3600,
        "max_alerts_per_symbol_per_day": 2,
        "global_merge_window_sec": 15 * 60,
        "scan_interval_sec": 120,
        "mute_until_ts": 0.0,
    }


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_resonance_config(path: str = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    cfg = default_resonance_config()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                cfg.update(raw)
        except Exception:
            pass
    else:
        try:
            _atomic_write_json(path, cfg)
        except Exception:
            pass
    cfg["rth_symbols"] = _clean_sym_list(cfg.get("rth_symbols") or DEFAULT_RTH_SYMBOLS)
    cfg["always_on_symbols"] = _clean_sym_list(cfg.get("always_on_symbols") or DEFAULT_ALWAYS_ON_SYMBOLS)
    ch_ids: List[int] = []
    for cid in cfg.get("target_channel_ids") or DEFAULT_TARGET_CHANNEL_IDS:
        try:
            iv = int(cid)
            if iv > 0 and iv not in ch_ids:
                ch_ids.append(iv)
        except Exception:
            continue
    cfg["target_channel_ids"] = ch_ids or list(DEFAULT_TARGET_CHANNEL_IDS)
    return cfg


def save_resonance_config(cfg: Dict[str, Any], path: str = DEFAULT_CONFIG_PATH) -> Dict[str, Any]:
    merged = default_resonance_config()
    merged.update(cfg or {})
    merged["rth_symbols"] = _clean_sym_list(merged.get("rth_symbols") or [])
    merged["always_on_symbols"] = _clean_sym_list(merged.get("always_on_symbols") or [])
    _atomic_write_json(path, merged)
    return merged


def _clean_sym_list(items: Sequence[Any]) -> List[str]:
    out: List[str] = []
    for item in items:
        s = str(item or "").strip().upper()
        if s in ("SKHY", "SK海力士", "海力士"):
            s = "SKHYNIX"
        if s and SYMBOL_RE.match(s) and s not in out:
            out.append(s)
    return out


def is_us_rth_or_premarket(now_utc: Optional[datetime] = None) -> bool:
    """美东周一至周五 08:00–16:00 ET（盘前 1.5h + 美股正盘）。"""
    dt = now_utc or datetime.now(timezone.utc)
    et = dt.astimezone(ET_TZ)
    if et.weekday() >= 5:
        return False
    mins = et.hour * 60 + et.minute
    return (8 * 60) <= mins <= (16 * 60)


def _et_date_str(now_utc: Optional[datetime] = None) -> str:
    dt = now_utc or datetime.now(timezone.utc)
    return dt.astimezone(ET_TZ).strftime("%Y-%m-%d")


def _http_get_json(url: str, timeout: float = 10.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "ZenoViewResonance/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_local_chart_json(symbol: str, tf: str, api_base: str = "http://127.0.0.1:8789", extended: bool = False) -> Optional[Dict[str, Any]]:
    ext_q = "&ext=1" if extended else ""
    url = f"{api_base.rstrip('/')}/api/chart?symbol={symbol.upper()}&tf={tf}{ext_q}"
    try:
        doc = _http_get_json(url, timeout=14.0)
        return doc if isinstance(doc, dict) else None
    except Exception:
        return None


def fetch_binance_perp_intraday_sr(symbol: str, tf: str) -> Tuple[Optional[Dict[str, Any]], Optional[float]]:
    """拉取币安 24H 永续（SOXLUSDT / SOXSUSDT / SKHYNIXUSDT）5m/15m K 线并计算当周期撑压天梯。"""
    bsym = BINANCE_PERP_MAP.get(symbol.upper())
    if not bsym or tf not in ("5m", "15m"):
        return None, None
    url = f"https://fapi.binance.com/fapi/v1/klines?symbol={bsym}&interval={tf}&limit=120"
    try:
        rows = _http_get_json(url, timeout=10.0)
        if not isinstance(rows, list) or len(rows) < 10:
            return None, None
        recs = []
        for r in rows:
            recs.append({
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
            })
        df = pd.DataFrame(recs)
        sr = compute_sr_ladder(df, symbol=symbol.upper(), tf=tf)
        last_close = float(df["close"].iloc[-1])
        return sr, last_close
    except Exception:
        return None, None


def evaluate_symbol_resonance(
    symbol: str,
    *,
    is_always_on: bool = False,
    now_utc: Optional[datetime] = None,
    tol_pct: float = 0.50,
    near_price_pct: float = 0.35,
    api_base: str = "http://127.0.0.1:8789",
    chart_fetcher: Optional[Callable[[str, str, bool], Optional[Dict[str, Any]]]] = None,
    perp_fetcher: Optional[Callable[[str, str], Tuple[Optional[Dict[str, Any]], Optional[float]]]] = None,
) -> Dict[str, Any]:
    """
    评估单只标的当前的 日K × (15m / 5m) 支撑/压力共振状态。
    返回结构包含 price、source、confluences（含是否满足 price_in_or_near）。
    """
    sym = symbol.upper()
    in_rth = is_us_rth_or_premarket(now_utc)
    c_fetch = chart_fetcher or (lambda s, tf, ext: fetch_local_chart_json(s, tf, api_base=api_base, extended=ext))
    p_fetch = perp_fetcher or fetch_binance_perp_intraday_sr

    daily_doc = c_fetch(sym, "1d", False)
    daily_sr = daily_doc.get("sr_ladder") if isinstance(daily_doc, dict) else None
    if not isinstance(daily_sr, dict):
        return {"symbol": sym, "ok": False, "reason": "no_daily_sr", "confluences": []}

    use_binance_perp = bool(
        sym in BINANCE_PERP_MAP
        and (sym == "SKHYNIX" or (is_always_on and not in_rth))
    )

    best_price: Optional[float] = None
    source_tag = "Binance 24H永续" if use_binance_perp else "美股盘中/盘前"
    found_by_side: Dict[str, Dict[str, Any]] = {}

    for tf in ("15m", "5m"):
        intra_sr: Optional[Dict[str, Any]] = None
        cur_price: Optional[float] = None
        if use_binance_perp:
            intra_sr, cur_price = p_fetch(sym, tf)
        else:
            idoc = c_fetch(sym, tf, True)
            if isinstance(idoc, dict):
                intra_sr = idoc.get("sr_ladder") if isinstance(idoc.get("sr_ladder"), dict) else None
                bars = idoc.get("bars") or []
                if isinstance(bars, list) and bars:
                    try:
                        cur_price = float(bars[-1].get("close"))
                    except Exception:
                        cur_price = None
        if cur_price is not None and math.isfinite(cur_price) and cur_price > 0 and best_price is None:
            best_price = cur_price
        if not isinstance(intra_sr, dict):
            continue
        confs = compute_sr_confluence(
            intra_sr,
            daily_sr,
            current_price=cur_price,
            tol_pct=tol_pct,
            near_price_pct=near_price_pct,
        )
        for cf in confs:
            side = str(cf.get("side") or "")
            if side not in ("support", "resistance"):
                continue
            enriched = dict(cf)
            enriched["symbol"] = sym
            enriched["tf"] = tf
            enriched["price"] = round(cur_price, 3 if (cur_price and cur_price < 10) else 2) if cur_price else None
            enriched["source"] = source_tag
            enriched["sl"] = daily_sr.get("sl") if side == "support" else daily_sr.get("short_sl")
            enriched["daily_r1"] = daily_sr.get("r1")
            enriched["daily_s1"] = daily_sr.get("s1")
            prev = found_by_side.get(side)
            # 优先保留 15m 或距离更近的共振
            if prev is None or (enriched.get("price_in_or_near") and not prev.get("price_in_or_near")):
                found_by_side[side] = enriched

    return {
        "symbol": sym,
        "ok": True,
        "price": best_price,
        "source": source_tag,
        "daily_sr": daily_sr,
        "confluences": list(found_by_side.values()),
    }


class ResonanceMonitorEngine:
    """带 5 层防刷屏护栏的持久化状态机。"""

    def __init__(
        self,
        config_path: str = DEFAULT_CONFIG_PATH,
        state_path: str = DEFAULT_STATE_PATH,
        api_base: str = "http://127.0.0.1:8789",
    ) -> None:
        self.config_path = config_path
        self.state_path = state_path
        self.api_base = api_base
        self.state: Dict[str, Any] = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        default_st: Dict[str, Any] = {
            "last_sent_global_ts": 0.0,
            "last_sent_by_key": {},
            "armed_by_key": {},
            "daily_counts": {},  # {"YYYY-MM-DD": {"MU": 1}}
            "pending_batch": [],
        }
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    default_st.update(raw)
            except Exception:
                pass
        return default_st

    def _save_state(self) -> None:
        try:
            _atomic_write_json(self.state_path, self.state)
        except Exception:
            pass

    def get_config(self) -> Dict[str, Any]:
        return load_resonance_config(self.config_path)

    def update_config(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        return save_resonance_config(cfg, self.config_path)

    def active_symbols_now(self, cfg: Optional[Dict[str, Any]] = None, now_utc: Optional[datetime] = None) -> List[Tuple[str, bool]]:
        c = cfg or self.get_config()
        in_rth = is_us_rth_or_premarket(now_utc)
        out: List[Tuple[str, bool]] = []
        seen = set()
        for s in c.get("always_on_symbols") or []:
            if s not in seen:
                seen.add(s)
                out.append((s, True))
        if in_rth:
            for s in c.get("rth_symbols") or []:
                if s not in seen:
                    seen.add(s)
                    out.append((s, False))
        return out

    def process_evaluations(
        self,
        eval_results: List[Dict[str, Any]],
        *,
        now_ts: Optional[float] = None,
        now_utc: Optional[datetime] = None,
        cfg: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        核心 5 层防刷屏过滤 & 15 分钟合并窗口状态机。
        返回本轮需要立即发送给 Discord 的事件列表（空列表表示不发送；>=1 项则合并为 1 张卡发出）。
        """
        c = cfg or self.get_config()
        t_now = time.time() if now_ts is None else float(now_ts)
        dt_now = now_utc or datetime.fromtimestamp(t_now, tz=timezone.utc)

        if not c.get("enabled", True):
            return []
        if float(c.get("mute_until_ts") or 0.0) > t_now:
            return []

        today_key = _et_date_str(dt_now)
        daily_counts = self.state.setdefault("daily_counts", {})
        # 只保留最近 3 天计数避免文件膨胀
        for k in list(daily_counts.keys()):
            if k != today_key:
                daily_counts.pop(k, None)
        today_map: Dict[str, int] = daily_counts.setdefault(today_key, {})

        armed_map: Dict[str, bool] = self.state.setdefault("armed_by_key", {})
        last_sent_map: Dict[str, float] = self.state.setdefault("last_sent_by_key", {})
        pending: List[Dict[str, Any]] = self.state.setdefault("pending_batch", [])

        escape_pct = float(c.get("hysteresis_escape_pct", 0.80))
        cooldown_sec = float(c.get("cooldown_sec", 4 * 3600))
        max_per_day = int(c.get("max_alerts_per_symbol_per_day", 2))
        merge_window_sec = float(c.get("global_merge_window_sec", 15 * 60))

        for res in eval_results:
            sym = str(res.get("symbol") or "").upper()
            if not sym or not res.get("ok"):
                continue
            confs = res.get("confluences") or []
            seen_sides = set()
            for cf in confs:
                side = str(cf.get("side") or "")
                if side not in ("support", "resistance"):
                    continue
                seen_sides.add(side)
                key = f"{sym}:{side}"
                p_dist = cf.get("price_dist_pct")
                in_or_near = bool(cf.get("price_in_or_near"))

                # 迟滞复位：未上膛时，必须价格远离共振区 >= escape_pct 才重新上膛
                if armed_map.get(key, True) is False:
                    if isinstance(p_dist, (int, float)) and float(p_dist) >= escape_pct:
                        armed_map[key] = True
                    continue

                if not in_or_near:
                    continue

                # 4 小时冷却 + 单日上限
                prev_ts = float(last_sent_map.get(key, 0.0))
                if (t_now - prev_ts) < cooldown_sec:
                    continue
                if int(today_map.get(sym, 0)) >= max_per_day:
                    continue

                # 避免重复塞进 pending_batch
                if any(p.get("dedup_key") == key for p in pending):
                    continue

                ev = dict(cf)
                ev["dedup_key"] = key
                ev["triggered_at"] = t_now
                pending.append(ev)

                # 立即上锁 + 记冷却 + 记单日计数
                armed_map[key] = False
                last_sent_map[key] = t_now
                today_map[sym] = int(today_map.get(sym, 0)) + 1

            # 如果某个方向不再存在共振结构，允许复位上膛
            for side in ("support", "resistance"):
                if side not in seen_sides:
                    key = f"{sym}:{side}"
                    if armed_map.get(key) is False:
                        armed_map[key] = True

        # 检查是否可以 flush pending_batch（受 15 分钟全局节流约束）
        to_send: List[Dict[str, Any]] = []
        last_global = float(self.state.get("last_sent_global_ts") or 0.0)
        if pending and (last_global <= 0.0 or (t_now - last_global) >= merge_window_sec):
            to_send = list(pending)
            self.state["pending_batch"] = []
            self.state["last_sent_global_ts"] = t_now

        self._save_state()
        return to_send

    def scan_once(
        self,
        *,
        dry_run: bool = False,
        chart_fetcher: Optional[Callable[[str, str, bool], Optional[Dict[str, Any]]]] = None,
        perp_fetcher: Optional[Callable[[str, str], Tuple[Optional[Dict[str, Any]], Optional[float]]]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """执行一次完整扫描，返回 (to_send_events, all_eval_results)。"""
        cfg = self.get_config()
        now_utc = datetime.now(timezone.utc)
        targets = self.active_symbols_now(cfg=cfg, now_utc=now_utc)
        if dry_run:
            # 干跑展示全部 9 只
            all_syms: List[Tuple[str, bool]] = []
            seen = set()
            for s in cfg.get("always_on_symbols") or []:
                seen.add(s)
                all_syms.append((s, True))
            for s in cfg.get("rth_symbols") or []:
                if s not in seen:
                    seen.add(s)
                    all_syms.append((s, False))
            targets = all_syms

        results: List[Dict[str, Any]] = []
        for sym, is_always in targets:
            res = evaluate_symbol_resonance(
                sym,
                is_always_on=is_always,
                now_utc=now_utc,
                tol_pct=float(cfg.get("tol_pct", 0.50)),
                near_price_pct=float(cfg.get("near_price_pct", 0.35)),
                api_base=self.api_base,
                chart_fetcher=chart_fetcher,
                perp_fetcher=perp_fetcher,
            )
            results.append(res)

        if dry_run:
            return [], results
        to_send = self.process_evaluations(results, now_utc=now_utc, cfg=cfg)
        return to_send, results


def format_resonance_discord_embed_dict(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """构建精炼、高可读的 Discord Embed（单票卡 或 多票同波汇总卡）。"""
    bjt_now = datetime.now(BJT_TZ).strftime("%m-%d %H:%M BJT")
    if len(events) == 1:
        ev = events[0]
        sym = ev["symbol"]
        is_sup = ev.get("side") == "support"
        icon = "🟢" if is_sup else "🔴"
        side_cn = "支撑共振 · 关注多头机会" if is_sup else "压力共振 · 警惕受阻/做空机会"
        color = 0x10B981 if is_sup else 0xF43F5E
        z = ev.get("zone") or [ev.get("intraday_level"), ev.get("daily_level")]
        zone_txt = f"{z[0]} ~ {z[1]}" if len(z) == 2 else "--"
        sl_label = "日K 多头防守 SL" if is_sup else "日K 空头止损"
        sl_val = ev.get("sl") or "--"
        return {
            "title": f"{icon} 【日分共振】{sym} · {side_cn}",
            "description": (
                f"**{ev.get('daily_key')}** 与 **{ev.get('tf')} {ev.get('intraday_key')}** 高度重合（价差仅 `{ev.get('diff_pct')}%`），"
                f"现价已贴近共振带。"
            ),
            "color": color,
            "fields": [
                {"name": "实时价格", "value": f"`{ev.get('price')}` ({ev.get('source', '')})", "inline": True},
                {"name": "共振区间", "value": f"`{zone_txt}`", "inline": True},
                {"name": sl_label, "value": f"`{sl_val}`", "inline": True},
                {
                    "name": "共振明细",
                    "value": f"• {ev.get('daily_key')}: `{ev.get('daily_level')}`\n• {ev.get('tf')} {ev.get('intraday_key')}: `{ev.get('intraday_level')}`",
                    "inline": False,
                },
            ],
            "footer": {"text": f"ZenoView 日分共振雷达 · 5层防刷屏 · {bjt_now} · zenoview.app"},
        }

    # 多标的合并汇总卡
    sup_cnt = sum(1 for e in events if e.get("side") == "support")
    res_cnt = len(events) - sup_cnt
    color = 0x10B981 if sup_cnt >= res_cnt else 0xF43F5E
    lines: List[str] = []
    for ev in events:
        is_sup = ev.get("side") == "support"
        icon = "🟢" if is_sup else "🔴"
        side_short = "支撑共振" if is_sup else "压力共振"
        z = ev.get("zone") or [ev.get("intraday_level"), ev.get("daily_level")]
        zone_txt = f"{z[0]}–{z[1]}" if len(z) == 2 else "--"
        lines.append(
            f"{icon} **{ev['symbol']}** {side_short} | 现价 `{ev.get('price')}` | "
            f"{ev.get('daily_key')}≈{ev.get('tf')}{ev.get('intraday_key')} (`{zone_txt}`, 差 `{ev.get('diff_pct')}%`)"
        )
    return {
        "title": f"⚡ 【日分共振汇总】同波 {len(events)} 只标的触发关键共振",
        "description": "\n".join(lines),
        "color": color,
        "footer": {"text": f"ZenoView 同波防刷屏合并卡 · 15m 节流 · {bjt_now} · zenoview.app"},
    }
