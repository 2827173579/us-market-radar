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
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET_TZ = timezone(timedelta(hours=-5))

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_FORECAST_PATH = os.path.join(BASE_DIR, "data_cache", "intraday_path_forecasts.json")
DEFAULT_SNAPSHOT_PATH = os.path.join(BASE_DIR, "data_cache", "latest_radar_snapshot.json")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "data_cache", "corridor_band_state.json")

BAND_WATCH_TICKERS: Tuple[str, ...] = ("QQQ", "SOXX")
BAND_HYSTERESIS_PCT: float = 0.0005  # 0.05% 回归滞回防贴线抖动
BAND_EVENT_COOLDOWN_SEC: float = 180.0  # 同方向穿越冷却 3 分钟防连续刷屏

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
    q = quote_lookup.get(symbol)
    if not isinstance(q, dict):
        return None, None
    px = None
    pct = None
    for k in ("active_price", "last", "ext_price", "price"):
        v = _safe_float(q.get(k))
        if v is not None and v > 0:
            px = v
            break
    for k in ("effective_pct", "pct_change", "change_pct", "ext_pct"):
        v = _safe_float(q.get(k))
        if v is not None:
            pct = v
            break
    return px, pct


def _build_linked_etf_line(ticker: str, quote_lookup: Dict[str, Any]) -> str:
    pairs = {
        "QQQ": ("TQQQ", "SQQQ"),
        "SOXX": ("SOXL", "SOXS"),
    }
    bull_tk, bear_tk = pairs.get(ticker, ("", ""))
    parts: List[str] = []
    for sub in (bull_tk, bear_tk):
        if not sub:
            continue
        px, pct = _extract_quote_price_pct(sub, quote_lookup)
        if px is not None:
            pct_s = f" (`{pct:+.2f}%`)" if pct is not None else ""
            parts.append(f"**{sub}** `${px:.2f}`{pct_s}")
    if not parts:
        return "🔗 **关联杠杆**：实时报价同步中"
    return "🔗 **关联 3X 杠杆**：" + " ｜ ".join(parts)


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
) -> Dict[str, Any]:
    """
    监测 QQQ / SOXX 蓝色波动带 (P25~P75) 上下沿穿越并发送 Discord Embed。
    返回 {"sent": [...], "transitions": [...], "blocked_reason": str}
    """
    res: Dict[str, Any] = {"sent": [], "transitions": [], "blocked_reason": ""}

    cur_et = now_et or datetime.now(ET_TZ)
    if cur_et.weekday() >= 5:
        res["blocked_reason"] = "WEEKEND"
        return res
    if session_code is not None and str(session_code).upper() != "REGULAR":
        res["blocked_reason"] = f"SESSION_{str(session_code).upper()}"
        return res

    hm_min = cur_et.hour * 60 + cur_et.minute
    try:
        import us_market_calendar as _umc
        end_min = _umc.get_us_market_close_minutes(cur_et.date()) - 10
    except Exception:
        end_min = 15 * 60 + 50
    if not (9 * 60 + 45 <= hm_min <= end_min):
        res["blocked_reason"] = "OUTSIDE_0945_1550_ET"
        return res

    if not isinstance(intraday_forecasts, dict):
        res["blocked_reason"] = "NO_FORECAST_DATA"
        return res
    by_ticker = intraday_forecasts.get("by_ticker")
    if not isinstance(by_ticker, dict) or not by_ticker:
        res["blocked_reason"] = "EMPTY_FORECASTS"
        return res

    day_et = cur_et.strftime("%Y-%m-%d")
    doc_date = str(intraday_forecasts.get("forecast_date") or "")
    if doc_date and doc_date != day_et:
        res["blocked_reason"] = "STALE_FORECAST_DATE"
        return res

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

    st_file = state_path or DEFAULT_STATE_PATH
    state = _load_json(st_file)
    if state.get("date_et") != day_et:
        state = {"date_et": day_et, "tickers": {}}
    tk_states = state.setdefault("tickers", {})

    wh_url = webhook_url if webhook_url is not None else get_band_webhook_url()
    bot_tok, bot_ch = get_band_bot_target()
    now_ts = time.time()
    slots = intraday_forecasts.get("time_slots") or []
    state_dirty = False

    try:
        import shared_alert_state
        has_shared = True
    except Exception:
        shared_alert_state = None
        has_shared = False

    for tk in tickers:
        item = by_ticker.get(tk)
        if not isinstance(item, dict) or str(item.get("status") or "").lower() != "ok":
            continue
        item_date = str(item.get("forecast_date") or doc_date or "")
        if item_date != day_et:
            continue

        p25_list = item.get("p25_prices") or []
        p50_list = item.get("p50_prices") or []
        p75_list = item.get("p75_prices") or []
        act_list = item.get("actual_prices") or []
        div = item.get("divergence") or {}

        latest_slot = item.get("latest_slot")
        if latest_slot is None:
            latest_slot = div.get("latest_slot")
        if latest_slot is None:
            for i in range(min(len(act_list), len(p75_list)) - 1, -1, -1):
                v = _safe_float(act_list[i])
                if v is not None and v > 0:
                    latest_slot = i
                    break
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

        rec = tk_states.get(tk) or {}
        prev_zone = rec.get("zone")
        if prev_zone is None and idx - 1 >= 3 and idx - 1 < len(act_list):
            prev_act = _safe_float(act_list[idx - 1])
            prev_p25 = _safe_float(p25_list[idx - 1], 0.0) or 0.0
            prev_p75 = _safe_float(p75_list[idx - 1], 0.0) or 0.0
            if prev_act and prev_p25 > 0 and prev_p75 > 0:
                prev_zone = classify_band_zone(prev_act, prev_p25, prev_p75)

        new_zone, event_code = evaluate_band_transition(prev_zone, cur_px, p25, p75)
        if prev_zone != new_zone:
            state_dirty = True

        if event_code is None:
            tk_states[tk] = {
                "zone": new_zone,
                "last_price": round(cur_px, 4),
                "last_slot": idx,
                "last_events": rec.get("last_events") or {},
            }
            continue

        res["transitions"].append({"ticker": tk, "from": prev_zone, "to": new_zone, "event": event_code, "price": cur_px})

        last_events = dict(rec.get("last_events") or {})
        last_ev_ts = float(last_events.get(event_code, 0.0) or 0.0)
        dedupe_key = f"{day_et}:BLUE_BAND:{tk}:{event_code}"

        cooldown_hit = (now_ts - last_ev_ts) < cooldown_sec
        shared_hit = bool(has_shared and shared_alert_state.is_sent(dedupe_key, max_age=cooldown_sec))

        if not cooldown_hit and not shared_hit:
            meta = EVENT_META[event_code]
            slot_time = (slots[idx] if idx < len(slots) else "") or str(div.get("latest_time") or cur_et.strftime("%H:%M"))
            pct_vs_p50 = ((cur_px - p50) / p50 * 100.0) if p50 > 0 else 0.0
            pct_day_s = f"（当日 `{live_pct:+.2f}%`）" if live_pct is not None else ""
            edge_name = "上沿 P75" if "UPPER" in event_code else "下沿 P25"
            edge_px = p75 if "UPPER" in event_code else p25
            edge_diff = ((cur_px - edge_px) / edge_px * 100.0) if edge_px > 0 else 0.0

            title = f"{meta['emoji']} 【{tk}】{meta['label']}"
            desc_lines = [
                f"**{tk}** 在 `{slot_time} ET` 触发 **{meta['label']}**",
                f"• **实时现价**：**`${cur_px:.2f}`**{pct_day_s} ｜ 相对{edge_name} (`${edge_px:.2f}`): `{edge_diff:+.2f}%`",
                f"• **蓝色波动带**：下沿 P25 `${p25:.2f}` ｜ 中位 P50 `${p50:.2f}` (`{pct_vs_p50:+.2f}%`) ｜ 上沿 P75 `${p75:.2f}`",
                f"• {_build_linked_etf_line(tk, quote_lookup)}",
                "",
                f"💡 {meta['advice']}",
            ]
            embed = {
                "title": title,
                "description": "\n".join(desc_lines),
                "color": meta["color"],
                "footer": {"text": f"小豆泥·蓝色波动带哨兵 ({day_et} {slot_time} ET)"},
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
            "zone": new_zone,
            "last_price": round(cur_px, 4),
            "last_slot": idx,
            "last_events": last_events,
        }

    if state_dirty or state.get("date_et") == day_et:
        _save_json_atomic(st_file, state)

    return res


def run_once_from_local_cache(dry_run: bool = False) -> Dict[str, Any]:
    """从本地缓存快照读取数据并运行一次蓝色波动带检测（支持 --dry-run）。"""
    if dry_run:
        os.environ["RADAR_DISABLE_EXTERNAL_ALERTS"] = "1"
    forecasts = _load_json(DEFAULT_FORECAST_PATH)
    snap = _load_json(DEFAULT_SNAPSHOT_PATH)
    tickers_map = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    res = dispatch_qqq_soxx_band_alerts(
        intraday_forecasts=forecasts,
        macro_data=tickers_map,
        session_code=snap.get("session_code"),
    )
    print(f"[BandSentinel] result: {json.dumps(res, ensure_ascii=False)}")
    return res


def main() -> None:
    parser = argparse.ArgumentParser(description="QQQ & SOXX 蓝色波动带 (P25~P75) Discord 哨兵")
    parser.add_argument("--once", action="store_true", help="读取本地缓存执行一次检查")
    parser.add_argument("--daemon", action="store_true", help="常驻轮询模式（每 30 秒检查一次）")
    parser.add_argument("--interval", type=int, default=30, help="常驻模式轮询间隔秒数")
    parser.add_argument("--dry-run", action="store_true", help="干跑测试，不发送真实 Discord 请求")
    args = parser.parse_args()

    if args.daemon:
        print("🚀 启动 QQQ & SOXX 蓝色波动带 Discord 哨兵常驻巡检...")
        while True:
            try:
                run_once_from_local_cache(dry_run=args.dry_run)
                time.sleep(max(10, int(args.interval)))
            except KeyboardInterrupt:
                print("\n[BandSentinel] 已手动停止。")
                break
            except Exception as e:
                print(f"[!] 轮询异常: {e}")
                time.sleep(10)
    else:
        run_once_from_local_cache(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
