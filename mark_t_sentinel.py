# -*- coding: utf-8 -*-
"""
独立外挂模块：Mark 正T 点位同步与 24H 实时轮询哨兵 (mark_t_sentinel.py)

设计红线：
1. 完全独立外挂：绝不触碰 V5.4 / V5.5.1 策略参数及三份生产账本；
2. 零硬编码凭证：严格从 `.env` / 环境变量读取 `DISCORD_BOT_TOKEN`；
3. 24H 全天候监控：
   - 池内标的（84 只）零成本直接复用 `data_cache/live_quotes.json` (10s 实时跳价) 与 `data_cache/latest_radar_snapshot.json`；
   - 池外临时标的（如 AEHR）自动走轻量 Yahoo v8 chart 补采实时/盘外价，不污染 84 标的池；
4. 所有确认表与触发提醒仅推送至私有 `#mark提示` 频道，绝不打扰大群。
"""

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
    KST_TZ = ZoneInfo("Asia/Seoul")
except Exception:  # pragma: no cover
    ET_TZ = timezone(timedelta(hours=-5))
    KST_TZ = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_PATH = os.path.join(BASE_DIR, ".env")
DEFAULT_STATE_PATH = os.path.join(BASE_DIR, "data_cache", "mark_t_watch_state.json")
DEFAULT_LIVE_QUOTES_PATH = os.path.join(BASE_DIR, "data_cache", "live_quotes.json")
DEFAULT_SNAPSHOT_PATH = os.path.join(BASE_DIR, "data_cache", "latest_radar_snapshot.json")
DEFAULT_MARK_CHANNEL_ID = "1578249500366213303"  # #mark提示

DISCORD_API_BASE = "https://discord.com/api/v10"
SELL_REARM_BUFFER_PCT = 0.003  # 录入时现价若已高于卖点，需回落至卖点下方 >=0.3% 后才重新激活卖点

_NON_TICKER_WORDS = frozenset({
    "BUY", "SELL", "STOP", "SL", "TP", "HTTP", "HTTPS", "WWW", "MARK",
    "CHAT", "SUBSTACK", "LIST", "CLEAR", "RESET", "DELETE", "DEL", "RM",
    "STATUS", "HELP", "NOTE", "UPDATE", "TODAY", "FRIDAY", "MONDAY",
    "TUESDAY", "WEDNESDAY", "THURSDAY",
})

_TICKER_LINE_RE = re.compile(r"^\s*\$?([A-Za-z][A-Za-z0-9.-]{0,7})(?![A-Za-z0-9])(.*)$")
_BUY_RE = re.compile(
    r"(?:买入|买点|挂买|买价|低吸|建仓|入场|接货|买|\bbuy\b)[^\d\r\n,，;；/]{0,12}(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_SELL_RE = re.compile(
    r"(?:卖出|卖点|止盈|高抛|目标价|目标|出货|t出|卖|\bsell\b|\btp\b)[^\d\r\n,，;；/]{0,12}(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_STOP_RE = re.compile(
    r"(?:止损|防守|割肉|损|\bstop\b|\bsl\b)[^\d\r\n,，;；/]{0,12}(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)

_THREAD_LOCK = threading.Lock()
_THREAD_STARTED = False
_EXT_QUOTE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_EXT_QUOTE_TTL_SEC = 12.0
_LAST_EOD_GRADE_CHECK_TS = 0.0
_EOD_GRADE_CHECK_INTERVAL_SEC = 300.0


def _sf(val: Any) -> Optional[float]:
    try:
        if val is None or val == "" or isinstance(val, bool):
            return None
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except Exception:
        return None


def _load_dotenv_if_needed(env_path: str = DEFAULT_ENV_PATH) -> None:
    if not env_path or not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and k not in os.environ:
                    os.environ[k] = v
    except Exception:
        pass


def _alerts_disabled() -> bool:
    v = str(os.environ.get("RADAR_DISABLE_EXTERNAL_ALERTS", "")).strip().lower()
    return v in ("1", "true", "yes", "on")


def _load_json_safe(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _strip_leading_mentions(text: str) -> str:
    return re.sub(r"^(?:\s*<@!?\d+>\s*)+", "", str(text or "")).strip()


def parse_channel_command(text: str) -> Optional[Dict[str, Any]]:
    """
    识别频道快捷管理指令：
      - 列表 / 清单 / 查看 / status -> {"cmd": "list"}
      - 清空 / 清除 / clear / reset -> {"cmd": "clear"}
      - 删 AEHR / 删除 AEHR COHR / 移除 AEHR -> {"cmd": "remove", "tickers": ["AEHR", ...]}
      - 复盘 / 蒸馏统计 / distill / review -> {"cmd": "distill_stats"}
    """
    s = _strip_leading_mentions(text)
    if not s:
        return None
    low = s.lower()
    if low in ("列表", "清单", "查看", "盯盘", "status", "list", "/list"):
        return {"cmd": "list"}
    if low in ("清空", "清除", "全部清空", "clear", "reset", "/clear"):
        return {"cmd": "clear"}
    if low in ("复盘", "蒸馏统计", "蒸馏", "统计", "distill", "review", "/review", "/distill"):
        return {"cmd": "distill_stats"}
    m_rm = re.match(r"^(?:删除|移除|取消|删|del|delete|rm|remove)\s+(.+)$", s, re.IGNORECASE)
    if m_rm:
        raw_tks = re.findall(r"[A-Za-z][A-Za-z0-9.-]{0,7}", m_rm.group(1))
        tks = [t.upper().strip(".") for t in raw_tks if t.upper() not in _NON_TICKER_WORDS]
        if tks:
            return {"cmd": "remove", "tickers": tks}
    return None


def parse_mark_message(text: str) -> List[Dict[str, Any]]:
    """
    解析 Mark 风格自然语言点位文本，返回规范化列表：
      [{"ticker": "COHR", "buy": 246.3, "sell": 259.1, "stop": 242.2}, ...]
    设计要点：
      - 兼容口语插词（如“止损的话看个人 242.2”、“止损放95.3”、“买入 37.05”）；
      - 无价格数字的闲聊行（如“然后我周三的be正t损了：”）自动跳过；
      - 同一消息内重复标的后出现者覆盖前者。
    """
    if not text:
        return []
    parsed_by_tk: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for raw_line in str(text).splitlines():
        line = _strip_leading_mentions(raw_line)
        if not line:
            continue
        # 去掉常见项目符号前缀
        line = re.sub(r"^[\-\*\•\·\d\.\)、]+\s*", "", line).strip()
        m = _TICKER_LINE_RE.match(line)
        if not m:
            continue
        tk = m.group(1).upper().strip(".")
        rest = m.group(2) or ""
        if not tk or tk in _NON_TICKER_WORDS or len(tk) > 8:
            continue
        # 若行内没有任何数字，必为闲聊行
        if not re.search(r"\d", rest):
            continue

        m_buy = _BUY_RE.search(rest)
        m_sell = _SELL_RE.search(rest)
        m_stop = _STOP_RE.search(rest)

        buy_v = _sf(m_buy.group(1)) if m_buy else None
        sell_v = _sf(m_sell.group(1)) if m_sell else None
        stop_v = _sf(m_stop.group(1)) if m_stop else None

        if buy_v is not None and buy_v <= 0:
            buy_v = None
        if sell_v is not None and sell_v <= 0:
            sell_v = None
        if stop_v is not None and stop_v <= 0:
            stop_v = None

        if buy_v is None and sell_v is None and stop_v is None:
            continue

        if tk not in parsed_by_tk:
            order.append(tk)
        parsed_by_tk[tk] = {
            "ticker": tk,
            "buy": round(buy_v, 4) if buy_v is not None else None,
            "sell": round(sell_v, 4) if sell_v is not None else None,
            "stop": round(stop_v, 4) if stop_v is not None else None,
            "raw_line": raw_line.strip(),
        }

    return [parsed_by_tk[tk] for tk in order]


def fetch_yahoo_out_of_pool_quote(ticker: str, timeout: float = 6.0) -> Optional[Dict[str, Any]]:
    """
    为不在 84 标的池内的临时美股（如 AEHR）抓取 24H 实时/夜盘报价：
      - 优先级 1：binance_equity_feed 24H 美股 L1 实时价（支持真夜盘/盘前/常规/盘后，~260ms）；
      - 优先级 2：Yahoo v8 chart 1m 报价兜底。
    """
    tk = str(ticker or "").strip().upper()
    if not tk:
        return None
    now_ts = time.time()
    cached = _EXT_QUOTE_CACHE.get(tk)
    if cached and (now_ts - cached[0]) < _EXT_QUOTE_TTL_SEC:
        return dict(cached[1])

    # Priority 1: Binance Equity 24H L1 feed (supports real overnight BlueOcean/24H pricing)
    try:
        import binance_equity_feed as _bn_ef
        bn_q, _ = _bn_ef.fetch_binance_equity_quotes([tk], max_workers=1, timeout=min(4.0, float(timeout)))
        bn_it = (bn_q or {}).get(tk) if isinstance(bn_q, dict) else None
        bn_px = _sf((bn_it or {}).get("price"))
        if bn_px is not None and bn_px > 0:
            out = {
                "ticker": tk,
                "regular_price": round(bn_px, 4),
                "ext_price": round(bn_px, 4),
                "pre_price": round(bn_px, 4),
                "post_price": round(bn_px, 4),
                "prev_close": None,
                "source": "binance_equity_24h",
            }
            _EXT_QUOTE_CACHE[tk] = (now_ts, out)
            return dict(out)
    except Exception:
        pass

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(tk)}"
        "?range=1d&interval=1m&includePrePost=true"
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
        result_list = ((raw.get("chart") or {}).get("result") or [])
        if not result_list:
            return None
        r0 = result_list[0] or {}
        meta = r0.get("meta") or {}
        reg_px = _sf(meta.get("regularMarketPrice"))
        pre_px = _sf(meta.get("preMarketPrice"))
        post_px = _sf(meta.get("postMarketPrice"))
        prev_close = _sf(meta.get("chartPreviousClose") or meta.get("previousClose"))

        # 最新 1m K 线收盘价（含盘前/盘后扩展时段）
        last_bar_px = None
        quotes = ((r0.get("indicators") or {}).get("quote") or [])
        if quotes and isinstance(quotes[0], dict):
            closes = quotes[0].get("close") or []
            for cv in reversed(closes):
                fv = _sf(cv)
                if fv is not None and fv > 0:
                    last_bar_px = fv
                    break

        out = {
            "ticker": tk,
            "regular_price": reg_px,
            "ext_price": last_bar_px or post_px or pre_px,
            "pre_price": pre_px,
            "post_price": post_px,
            "prev_close": prev_close,
            "source": "yahoo_chart_1m",
        }
        _EXT_QUOTE_CACHE[tk] = (now_ts, out)
        return dict(out)
    except Exception:
        return None


_CRYPTO_TICKERS = frozenset({"BTC-USD", "ETH-USD", "SOL-USD", "BTCUSDT", "ETHUSDT", "SOLUSDT"})


def _is_crypto_ticker(ticker: str) -> bool:
    tk = str(ticker or "").strip().upper()
    return tk in _CRYPTO_TICKERS or tk.endswith("-USD") or tk.endswith("USDT")


def _session_price_label(session_code: str, used_ext: bool) -> str:
    sc = str(session_code or "").upper()
    if sc == "REGULAR" and not used_ext:
        return "常规盘"
    if sc == "PRE_MARKET":
        return "盘前"
    if sc in ("POST_MARKET", "AFTER_HOURS"):
        return "盘后"
    if sc in ("OVERNIGHT", "OVERNIGHT_23X5"):
        return "官方夜盘 23/5"
    if sc == "MAINTENANCE_PAUSE":
        return "维护休市"
    if sc in ("WEEKEND", "WEEKEND_CLOSED", "HOLIDAY"):
        return "休市参考"
    return "盘外薄盘" if used_ext else "现价"


def resolve_live_price_for_ticker(
    ticker: str,
    live_quotes: Dict[str, Any],
    snapshot: Dict[str, Any],
    ext_fetcher=fetch_yahoo_out_of_pool_quote,
) -> Optional[Dict[str, Any]]:
    """
    统一解析单个标的的 24H 有效价格：
      - 池内标的优先取 10s live_quotes.json，补充 snapshot 量化字段；
      - 池外标的走轻量 Yahoo 补采。
    返回 {"price": float, "regular_price": float|None, "session_code": str, "price_label": str, "in_pool": bool, "snap_item": dict|None}
    """
    tk = str(ticker or "").strip().upper()
    lq_map = (live_quotes.get("q") or live_quotes.get("quotes") or {}) if isinstance(live_quotes, dict) else {}
    snap_tickers = (snapshot.get("tickers") or {}) if isinstance(snapshot, dict) else {}
    session_code = str(
        (live_quotes.get("session") if isinstance(live_quotes, dict) else None)
        or (snapshot.get("session_code") if isinstance(snapshot, dict) else None)
        or "REGULAR"
    ).upper()

    lq_item = lq_map.get(tk) if isinstance(lq_map, dict) else None
    snap_item = snap_tickers.get(tk) if isinstance(snap_tickers, dict) else None

    if isinstance(lq_item, dict) or isinstance(snap_item, dict):
        reg_p = _sf((lq_item or {}).get("p")) or _sf((snap_item or {}).get("last")) or _sf((snap_item or {}).get("price"))
        ext_p = _sf((lq_item or {}).get("ep")) or _sf((snap_item or {}).get("ext_price"))
        if session_code == "REGULAR":
            px = reg_p if (reg_p and reg_p > 0) else ext_p
            used_ext = not (reg_p and reg_p > 0)
        else:
            if ext_p and ext_p > 0:
                px = ext_p
                used_ext = True
            else:
                px = reg_p
                used_ext = False
        if px and px > 0:
            return {
                "price": round(px, 4),
                "regular_price": round(reg_p, 4) if (reg_p and reg_p > 0) else None,
                "session_code": session_code,
                "price_label": _session_price_label(session_code, used_ext),
                "in_pool": True,
                "snap_item": snap_item if isinstance(snap_item, dict) else None,
            }

    # 池外标的补采
    ext_q = ext_fetcher(tk) if callable(ext_fetcher) else None
    if isinstance(ext_q, dict):
        reg_p = _sf(ext_q.get("regular_price"))
        ext_p = _sf(ext_q.get("ext_price"))
        if session_code == "REGULAR":
            px = reg_p if (reg_p and reg_p > 0) else ext_p
            used_ext = not (reg_p and reg_p > 0)
        else:
            if ext_p and ext_p > 0:
                px = ext_p
                used_ext = True
            else:
                px = reg_p
                used_ext = False
        if px and px > 0:
            return {
                "price": round(px, 4),
                "regular_price": round(reg_p, 4) if (reg_p and reg_p > 0) else None,
                "session_code": session_code,
                "price_label": _session_price_label(session_code, used_ext),
                "in_pool": False,
                "snap_item": None,
            }
    return None


def _fmt_px(v: Optional[float]) -> str:
    if v is None:
        return "--"
    return f"${v:,.2f}"


def build_quant_resonance_summary(
    ticker: str,
    trigger_type: str,
    live_px: float,
    watch_item: Dict[str, Any],
    price_info: Dict[str, Any],
    snapshot: Dict[str, Any],
) -> str:
    """
    结合量化雷达筹码位 (S1/S2/R1/R2)、猎杀区、5m 量价诊断与大盘气象给出实战共振建议。
    """
    snap_item = price_info.get("snap_item")
    if not isinstance(snap_item, dict):
        return "ℹ️ 池外标的（无筹码/量价模型），纯按 Mark 点位执行，建议自行留意 5m 放量承接与仓位风控。"

    s1 = _sf(snap_item.get("s1"))
    s2 = _sf(snap_item.get("s2"))
    r1 = _sf(snap_item.get("r1"))
    r2 = _sf(snap_item.get("r2"))
    vwap = _sf(snap_item.get("vwap"))
    rvol_5m = _sf(snap_item.get("rvol_5m"))
    diag = snap_item.get("sr_touch_diag") if isinstance(snap_item.get("sr_touch_diag"), dict) else {}
    touch_state = str(diag.get("touch_state") or "").upper()
    touch_label = str(diag.get("touch_label") or "").strip()
    sw_key = str(diag.get("sweep_anchor_key") or "S1")
    sw_lo = _sf(diag.get("sweep_zone_low"))
    sw_hi = _sf(diag.get("sweep_zone_high"))
    in_sweep = bool(sw_lo and sw_hi and sw_lo <= live_px <= sw_hi)
    cmf_6 = _sf(diag.get("cmf_6"))

    is_crash_halt = bool(snap_item.get("is_crash_halt") or snap_item.get("is_cooling_halt"))
    weather = str((snapshot or {}).get("weather") or "").strip()
    session_code = str(price_info.get("session_code") or "REGULAR").upper()

    parts: List[str] = []

    # 1) 筹码位与猎杀区共振
    lvl_bits = []
    if s2:
        lvl_bits.append(f"S2 {_fmt_px(s2)}")
    if s1:
        lvl_bits.append(f"S1 {_fmt_px(s1)}")
    if r1:
        lvl_bits.append(f"R1 {_fmt_px(r1)}")
    if r2:
        lvl_bits.append(f"R2 {_fmt_px(r2)}")
    if lvl_bits:
        parts.append("量化点位：" + " / ".join(lvl_bits))

    if in_sweep:
        parts.append(f"⚡ 现价正落入量化猎杀区({sw_key} {_fmt_px(sw_lo)}~{_fmt_px(sw_hi)})，防假破位扫损")
    elif trigger_type == "BUY" and s2 and abs(live_px - s2) / s2 <= 0.012:
        parts.append(f"🎯 买点紧贴量化 S2 支撑({_fmt_px(s2)})，结构共振较强")
    elif trigger_type == "BUY" and s1 and abs(live_px - s1) / s1 <= 0.012:
        parts.append(f"🎯 买点紧贴量化 S1 支撑({_fmt_px(s1)})，结构共振较强")
    elif trigger_type == "SELL" and r1 and live_px >= r1 * 0.992:
        parts.append(f"🎯 卖点临近/突破量化 R1 阻力({_fmt_px(r1)})，适合按计划分批落袋")

    # 2) 量价承接与大盘风控研判
    if trigger_type == "BUY":
        if touch_state == "BREAKDOWN_ACCEL":
            parts.append(f"🛑 量化防飞刀警告：{touch_label or '放量破位加速'}，建议慎急接左侧，等 5m 止跌收回再进")
        elif touch_state in ("SWEEP_RECLAIM", "TRUE_ABSORPTION"):
            parts.append(f"✅ 量化共振偏多：{touch_label}，买盘承接有效，可按计划分批低吸")
        elif touch_state == "SHORT_COVERING":
            parts.append(f"⚠️ 量化偏谨慎：{touch_label}（量能偏弱），建议轻仓试单防二次回踩")
        else:
            micro = []
            if vwap:
                micro.append(f"VWAP {_fmt_px(vwap)}({'上' if live_px >= vwap else '下'})")
            if rvol_5m is not None:
                micro.append(f"5m量比 {rvol_5m:.2f}x")
            if cmf_6 is not None:
                micro.append(f"CMF {cmf_6:+.0f}%")
            if micro:
                parts.append("微观状态：" + " · ".join(micro))

        if is_crash_halt:
            parts.append("⚠️ 标的处于量化暴跌熔断/冷静期，务必轻仓试错、严守止损")
        if weather and ("暴雨" in weather or "空仓" in weather):
            parts.append(f"⚠️ 大盘气象【{weather}】，逆势正T务必严控仓位")
    elif trigger_type == "STOP":
        if s2 and live_px > s2:
            parts.append(f"下方次级量化防线：S2 {_fmt_px(s2)}，严守纪律勿扛单")
        else:
            parts.append("已失守近端量化支撑区，严守止损纪律防深套")
    elif trigger_type == "SELL":
        # 挑选现价上方最近一道阻力/压力位（若现价在 S1 下方则 S1 转为上档压制）
        above_lvls = []
        if s1 and s1 > live_px * 1.002:
            above_lvls.append(("原支撑转压制 S1", s1))
        if r1 and r1 > live_px * 1.002:
            above_lvls.append(("阻力 R1", r1))
        if r2 and r2 > live_px * 1.002:
            above_lvls.append(("进阶阻力 R2", r2))
        if above_lvls:
            lbl_n, px_n = min(above_lvls, key=lambda x: x[1])
            parts.append(f"上方最近压制 {lbl_n} {_fmt_px(px_n)}，可优先落袋正T利润")
        elif r2:
            parts.append(f"已突破上方主要阻力区 (R2 {_fmt_px(r2)})，可按计划落袋或移动止盈")

    if session_code != "REGULAR":
        parts.append(f"🌙 当前为{price_info.get('price_label', '薄盘时段')}，盘口点差偏宽，挂单优先用限价单")

    return "\n".join(parts)


def merge_watchlist_entries(
    state: Dict[str, Any],
    parsed_items: List[Dict[str, Any]],
    live_quotes: Dict[str, Any],
    snapshot: Dict[str, Any],
    now_ts: Optional[float] = None,
    ext_fetcher=fetch_yahoo_out_of_pool_quote,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    将新解析的点位写入/合并至 state["items"]：
      - 若本次为新批次（>=3 只且距上次批量录入 > 6 小时或跨美东日期），自动替换旧清单；
      - 否则按标的增量更新（支持只改止损或只改 1~3 只存储股）。
    返回 (updated_state, merge_meta)
    """
    now_t = float(now_ts if now_ts is not None else time.time())
    now_et = datetime.fromtimestamp(now_t, tz=ET_TZ)
    today_et = now_et.strftime("%Y-%m-%d")

    existing = dict(state.get("items") or {})
    last_batch_ts = float(state.get("last_batch_ts") or 0.0)
    last_batch_date = str(state.get("last_batch_date_et") or "")

    replaced_old = False
    if len(parsed_items) >= 3 and existing:
        if (last_batch_date and last_batch_date != today_et) or (last_batch_ts > 0 and (now_t - last_batch_ts) > 6 * 3600):
            existing = {}
            replaced_old = True

    updated_tickers: List[str] = []
    price_snapshots: Dict[str, Optional[Dict[str, Any]]] = {}

    for item in parsed_items:
        tk = item["ticker"]
        prev = existing.get(tk) or {}
        pinfo = resolve_live_price_for_ticker(tk, live_quotes, snapshot, ext_fetcher=ext_fetcher)
        price_snapshots[tk] = pinfo
        cur_px = pinfo["price"] if pinfo else None

        new_buy = item["buy"] if item["buy"] is not None else _sf(prev.get("buy"))
        new_sell = item["sell"] if item["sell"] is not None else _sf(prev.get("sell"))
        new_stop = item["stop"] if item["stop"] is not None else _sf(prev.get("stop"))

        buy_changed = (item["buy"] is not None and item["buy"] != _sf(prev.get("buy")))
        sell_changed = (item["sell"] is not None and item["sell"] != _sf(prev.get("sell")))
        stop_changed = (item["stop"] is not None and item["stop"] != _sf(prev.get("stop")))
        is_new = tk not in prev

        buy_triggered = False if (is_new or buy_changed) else bool(prev.get("buy_triggered", False))
        sell_triggered = False if (is_new or sell_changed) else bool(prev.get("sell_triggered", False))
        stop_triggered = False if (is_new or stop_changed) else bool(prev.get("stop_triggered", False))

        # 卖点武装状态：
        #   - 正T计划（含买点 buy）：必须先触发买点 (buy_triggered=True) 才允许触发卖点止盈，绝不在没接货前误报卖出！
        #   - 纯卖点计划（仅给 sell 无 buy）：现价低于卖点时武装，若录入时已高于卖点则等回落 >=0.3% 后武装。
        if is_new or sell_changed or buy_changed:
            if new_buy is not None:
                sell_armed = bool(buy_triggered)
            elif new_sell is not None and cur_px is not None:
                sell_armed = bool(cur_px < new_sell)
            else:
                sell_armed = True
        else:
            sell_armed = bool(prev.get("sell_armed", False if new_buy is not None else True))

        existing[tk] = {
            "ticker": tk,
            "buy": new_buy,
            "sell": new_sell,
            "stop": new_stop,
            "buy_triggered": buy_triggered,
            "sell_triggered": sell_triggered,
            "stop_triggered": stop_triggered,
            "sell_armed": sell_armed,
            "init_price": cur_px,
            "updated_ts": now_t,
            "updated_et": now_et.strftime("%Y-%m-%d %H:%M:%S"),
        }
        updated_tickers.append(tk)

    state["items"] = existing
    if len(parsed_items) >= 3:
        state["last_batch_ts"] = now_t
        state["last_batch_date_et"] = today_et
    state["updated_at_ts"] = now_t
    return state, {
        "replaced_old": replaced_old,
        "updated_tickers": updated_tickers,
        "price_snapshots": price_snapshots,
        "total_count": len(existing),
    }


def reset_extended_buy_locks_at_rth_open(
    state: Dict[str, Any],
    now_ts: Optional[float] = None,
    session_override: Optional[str] = None,
) -> List[str]:
    """
    09:30 ET 开盘重置护栏：
    进入美股常规盘 (REGULAR) 时，自动重置仅在官方夜盘 23/5 或盘前薄盘触发过的买入提醒锁，
    避免盘外插针提前消耗常规盘正式买入提醒（每个交易日每只标的最多重置一次）。
    """
    items = state.get("items") or {}
    if not items:
        return []
    now_t = float(now_ts if now_ts is not None else time.time())
    dt_et = datetime.fromtimestamp(now_t, tz=ET_TZ)
    try:
        import us_session_23x5 as _u235
        sinfo = _u235.get_us_session_23x5_info(dt_et)
        cur_state = str(session_override or sinfo["state"]).upper()
        trade_date_et = sinfo["trade_date_et"]
    except Exception:
        cur_state = str(session_override or ("REGULAR" if (9 * 60 + 30 <= dt_et.hour * 60 + dt_et.minute < 16 * 60) else "OVERNIGHT_23X5")).upper()
        trade_date_et = dt_et.strftime("%Y-%m-%d")

    if cur_state != "REGULAR":
        return []

    reset_tks: List[str] = []
    for tk, w in items.items():
        if not isinstance(w, dict) or _is_crypto_ticker(tk):
            continue
        if not w.get("buy_triggered"):
            continue
        if w.get("sell_triggered") or w.get("stop_triggered"):
            continue
        if w.get("rth_buy_reset_date") == trade_date_et:
            continue
        trig_sess = str(w.get("buy_triggered_session") or "").upper()
        if trig_sess in ("OVERNIGHT_23X5", "OVERNIGHT", "PRE_MARKET"):
            w["buy_triggered"] = False
            w["sell_armed"] = False
            w["rth_buy_reset_date"] = trade_date_et
            w["buy_triggered_session"] = ""
            reset_tks.append(tk)
    if reset_tks:
        state["_ext_price_dirty"] = True
    return reset_tks


def evaluate_watch_triggers(
    state: Dict[str, Any],
    live_quotes: Dict[str, Any],
    snapshot: Dict[str, Any],
    now_ts: Optional[float] = None,
    ext_fetcher=fetch_yahoo_out_of_pool_quote,
) -> List[Dict[str, Any]]:
    """
    24H 全天候检查所有盯盘标的，返回本轮触发的告警列表，并原地更新 state 去重标记：
      - 维护期 (20:00-21:00 ET) 与交接缓冲 (03:55-04:00 ET) 自动静默美股告警（纯加密 BTC 不受影响）；
      - 09:30 ET 进入常规盘时自动重置仅在夜盘/盘前薄盘触发过的买入提醒锁。
    """
    items = state.get("items") or {}
    if not items:
        return []
    now_t = float(now_ts if now_ts is not None else time.time())
    dt_et = datetime.fromtimestamp(now_t, tz=ET_TZ)

    us_muted = False
    us_trade_date_et = dt_et.strftime("%Y-%m-%d")
    clock_state = None
    try:
        import us_session_23x5 as _u235
        sinfo = _u235.get_us_session_23x5_info(dt_et)
        us_muted = bool(sinfo.get("is_us_alert_muted", False))
        us_trade_date_et = str(sinfo.get("trade_date_et") or us_trade_date_et)
        clock_state = str(sinfo.get("state") or "")
    except Exception:
        pass

    # 若外部行情文件未指定时段，按时钟状态兜底；进入 REGULAR 自动执行 09:30 ET 盘外买入锁重置
    lq_sess = str((live_quotes.get("session") if isinstance(live_quotes, dict) else "") or "").upper()
    eff_rth_state = "REGULAR" if (lq_sess == "REGULAR" or clock_state == "REGULAR") else (lq_sess or clock_state)
    reset_extended_buy_locks_at_rth_open(state, now_ts=now_t, session_override=eff_rth_state)

    alerts: List[Dict[str, Any]] = []

    for tk, w in items.items():
        if not isinstance(w, dict):
            continue
        # 维护停盘 (20:00-21:00 ET) 与交接缓冲 (03:55-04:00 ET) 暂停美股告警，纯加密不受影响
        if us_muted and not _is_crypto_ticker(tk):
            continue
        pinfo = resolve_live_price_for_ticker(tk, live_quotes, snapshot, ext_fetcher=ext_fetcher)
        if not pinfo:
            continue
        px = pinfo["price"]
        if not pinfo.get("in_pool"):
            if _sf(w.get("last_price")) != px:
                w["last_price"] = px
                w["last_price_label"] = pinfo.get("price_label") or "现价"
                w["last_price_ts"] = now_t
                state["_ext_price_dirty"] = True
        buy_p = _sf(w.get("buy"))
        sell_p = _sf(w.get("sell"))
        stop_p = _sf(w.get("stop"))

        # 卖点武装护栏：
        #   - 有买点的正T标的：严格要求 buy_triggered=True 后才允许触发 SELL，绝不在还没触发买点前误报卖点！
        #   - 纯卖点（无买点）标的：录入时高于卖点则回落至卖点下方 >=0.3% 后再武装。
        if buy_p is None and sell_p is not None and not w.get("sell_armed", True):
            if px <= sell_p * (1.0 - SELL_REARM_BUFFER_PCT):
                w["sell_armed"] = True

        # 优先级 1：止损（若直接跳空跌破买点+止损，合并播报止损防双弹窗）
        if stop_p is not None and not w.get("stop_triggered", False) and px <= stop_p:
            also_below_buy = bool(buy_p is not None and not w.get("buy_triggered", False) and px <= buy_p)
            w["stop_triggered"] = True
            w["stop_triggered_ts"] = now_t
            if also_below_buy:
                w["buy_triggered"] = True
                w["buy_triggered_ts"] = now_t
                w["buy_triggered_session"] = str(pinfo.get("session_code") or clock_state or "REGULAR").upper()
                w["buy_triggered_trade_date"] = us_trade_date_et
            alerts.append({
                "type": "STOP",
                "ticker": tk,
                "price": px,
                "price_info": pinfo,
                "watch_item": dict(w),
                "also_below_buy": also_below_buy,
                "quant_summary": build_quant_resonance_summary(tk, "STOP", px, w, pinfo, snapshot),
            })
            continue

        # 优先级 2：买入点位
        if buy_p is not None and not w.get("buy_triggered", False) and px <= buy_p:
            w["buy_triggered"] = True
            w["buy_triggered_ts"] = now_t
            w["buy_triggered_session"] = str(pinfo.get("session_code") or clock_state or "REGULAR").upper()
            w["buy_triggered_trade_date"] = us_trade_date_et
            w["sell_armed"] = True  # 触发买点后必然武装正T卖点
            alerts.append({
                "type": "BUY",
                "ticker": tk,
                "price": px,
                "price_info": pinfo,
                "watch_item": dict(w),
                "also_below_buy": False,
                "quant_summary": build_quant_resonance_summary(tk, "BUY", px, w, pinfo, snapshot),
            })
            continue

        # 优先级 3：卖出/止盈点位（正T标的必须先触发买点；纯卖点标的需 sell_armed=True）
        can_sell = bool(w.get("buy_triggered", False)) if buy_p is not None else bool(w.get("sell_armed", True))
        if sell_p is not None and not w.get("sell_triggered", False) and can_sell and px >= sell_p:
            w["sell_triggered"] = True
            w["sell_triggered_ts"] = now_t
            alerts.append({
                "type": "SELL",
                "ticker": tk,
                "price": px,
                "price_info": pinfo,
                "watch_item": dict(w),
                "had_buy_trigger": bool(w.get("buy_triggered", False)),
                "quant_summary": build_quant_resonance_summary(tk, "SELL", px, w, pinfo, snapshot),
            })

    return alerts


def build_confirmation_embed(
    state: Dict[str, Any],
    merge_meta: Dict[str, Any],
    snapshot: Dict[str, Any],
    title_override: Optional[str] = None,
) -> Dict[str, Any]:
    """构建《已录入 Mark 正T 盯盘清单 × 量化雷达对账》Discord Embed。"""
    items = state.get("items") or {}
    snap_tickers = (snapshot.get("tickers") or {}) if isinstance(snapshot, dict) else {}
    psnaps = merge_meta.get("price_snapshots") or {}

    lines: List[str] = []
    for tk, w in items.items():
        b_s = _fmt_px(_sf(w.get("buy")))
        s_s = _fmt_px(_sf(w.get("sell")))
        sl_s = _fmt_px(_sf(w.get("stop")))
        pinfo = psnaps.get(tk)
        px = pinfo["price"] if isinstance(pinfo, dict) else _sf(w.get("init_price"))
        px_lbl = pinfo.get("price_label", "现价") if isinstance(pinfo, dict) else "现价"
        s_it = snap_tickers.get(tk) if isinstance(snap_tickers, dict) else None

        tag_bits = []
        if px:
            tag_bits.append(f"{px_lbl} `{_fmt_px(px)}`")
        if isinstance(s_it, dict):
            s2 = _sf(s_it.get("s2"))
            s1 = _sf(s_it.get("s1"))
            if s2 and s1:
                tag_bits.append(f"量化 S2 `{_fmt_px(s2)}` / S1 `{_fmt_px(s1)}`")
        else:
            tag_bits.append("池外自动补采")

        if w.get("buy") and not w.get("buy_triggered"):
            tag_bits.append("待触买点")
        elif w.get("sell") and not w.get("sell_armed", True):
            tag_bits.append("待回落激活卖点")

        status_flags = []
        if w.get("buy_triggered"):
            status_flags.append("买✅")
        if w.get("sell_triggered"):
            status_flags.append("卖✅")
        if w.get("stop_triggered"):
            status_flags.append("损🛑")
        flag_str = f" [{' '.join(status_flags)}]" if status_flags else ""

        lines.append(
            f"**{tk}**{flag_str}｜买 `{b_s}` · 卖 `{s_s}` · 损 `{sl_s}`\n"
            f"└ {' · '.join(tag_bits)}"
        )

    if not lines:
        desc = "当前 Mark 盯盘清单为空。直接把点位文本复制粘贴发到这里即可自动开始 24H 盯盘。"
    else:
        header = "已自动替换为今日新清单" if merge_meta.get("replaced_old") else f"已同步更新 {len(merge_meta.get('updated_tickers') or [])} 只标的"
        if title_override:
            header = f"共监控 {len(items)} 只标的（24H 全天候实时轮询）"
        desc = f"{header}\n\n" + "\n".join(lines)

    if len(desc) > 3950:
        desc = desc[:3940] + "\n..."

    now_kst = datetime.now(KST_TZ).strftime("%m-%d %H:%M KST")
    return {
        "title": title_override or f"📋 Mark 正T 盯盘已启动（共 {len(items)} 只 · 24H 轮询）",
        "description": desc,
        "color": 0x3B82F6,
        "footer": {"text": f"指令：列表 / 复盘 / 蒸馏统计 / 清空 / 删 代码 ｜ 量化雷达联动 · {now_kst}"},
    }


def build_trigger_embed(alert: Dict[str, Any]) -> Dict[str, Any]:
    """构建 买入 / 卖出 / 止损 触发播报卡片（带量化雷达联动研判）。"""
    atype = alert["type"]
    tk = alert["ticker"]
    px = alert["price"]
    pinfo = alert["price_info"]
    w = alert["watch_item"]
    px_lbl = pinfo.get("price_label", "现价")
    now_kst = datetime.now(KST_TZ).strftime("%m-%d %H:%M KST")

    if atype == "BUY":
        title = f"🟢 【{tk}】触发 Mark 买入点位 ({_fmt_px(w.get('buy'))}) · {px_lbl}"
        color = 0x10B981
        target_line = (
            f"**{px_lbl}**：`{_fmt_px(px)}` (≤ 买点 `{_fmt_px(w.get('buy'))}`)\n"
            f"**Mark 计划**：买 `{_fmt_px(w.get('buy'))}` ｜ 卖 `{_fmt_px(w.get('sell'))}` ｜ 损 `{_fmt_px(w.get('stop'))}`"
        )
    elif atype == "SELL":
        sub = "正T止盈到位" if alert.get("had_buy_trigger") else "触发卖出点位 · 底仓参考"
        title = f"🟣 【{tk}】{sub} ({_fmt_px(w.get('sell'))}) · {px_lbl}"
        color = 0xA855F7
        target_line = (
            f"**{px_lbl}**：`{_fmt_px(px)}` (≥ 卖点 `{_fmt_px(w.get('sell'))}`)\n"
            f"**Mark 计划**：买 `{_fmt_px(w.get('buy'))}` ｜ 卖 `{_fmt_px(w.get('sell'))}` ｜ 损 `{_fmt_px(w.get('stop'))}`"
        )
    else:
        extra = "（已同步跌穿买点）" if alert.get("also_below_buy") else ""
        title = f"🔴 【{tk}】触发 Mark 止损点位 ({_fmt_px(w.get('stop'))}){extra} · {px_lbl}"
        color = 0xEF4444
        target_line = (
            f"**{px_lbl}**：`{_fmt_px(px)}` (≤ 止损 `{_fmt_px(w.get('stop'))}`)\n"
            f"**Mark 计划**：买 `{_fmt_px(w.get('buy'))}` ｜ 卖 `{_fmt_px(w.get('sell'))}` ｜ 损 `{_fmt_px(w.get('stop'))}`"
        )

    quant_block = alert.get("quant_summary") or ""
    desc = f"{target_line}\n\n**🧠 量化雷达联动研判**\n{quant_block}"
    return {
        "title": title,
        "description": desc,
        "color": color,
        "footer": {"text": f"Mark 正T 24H 哨兵 · {now_kst}"},
    }


def _discord_api_request(
    method: str,
    path: str,
    bot_token: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 10.0,
) -> Any:
    url = f"{DISCORD_API_BASE}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bot {bot_token}",
        "User-Agent": "QuantRadarMarkSentinel/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="ignore")
        return json.loads(body) if body else {}


def fetch_new_channel_messages(
    channel_id: str,
    bot_token: str,
    after_message_id: Optional[str] = None,
    limit: int = 10,
) -> List[Dict[str, Any]]:
    if after_message_id:
        path = f"/channels/{channel_id}/messages?after={urllib.parse.quote(str(after_message_id))}&limit={int(limit)}"
    else:
        path = f"/channels/{channel_id}/messages?limit={int(limit)}"
    msgs = _discord_api_request("GET", path, bot_token)
    if not isinstance(msgs, list):
        return []
    # Discord 返回默认新->旧，翻转为旧->新按时间顺序处理
    return sorted(msgs, key=lambda m: int(str(m.get("id") or "0")))


def send_channel_embed(channel_id: str, bot_token: str, embed: Dict[str, Any], content: str = "") -> bool:
    if _alerts_disabled() or not bot_token or not channel_id:
        return False
    body: Dict[str, Any] = {"embeds": [embed]}
    if content:
        body["content"] = content
    _discord_api_request("POST", f"/channels/{channel_id}/messages", bot_token, payload=body)
    return True


def run_mark_sentinel_once(
    state_path: str = DEFAULT_STATE_PATH,
    live_quotes_path: str = DEFAULT_LIVE_QUOTES_PATH,
    snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
    channel_id: Optional[str] = None,
    bot_token: Optional[str] = None,
    ext_fetcher=fetch_yahoo_out_of_pool_quote,
    now_ts: Optional[float] = None,
    samples_path: Optional[str] = None,
    outcomes_path: Optional[str] = None,
    daily_bars_fetcher=None,
    bars_5m_fetcher=None,
    force_eod_check: bool = False,
) -> Dict[str, Any]:
    """
    执行单轮 Mark 哨兵：
      1. 拉取 `#mark提示` 新消息（忽略机器人自身消息）-> 执行快捷指令或解析新点位、冻结 T0 蒸馏样本并回复确认表；
      2. 对全部监控标的做 24H 价格比对 -> 触发买/卖/止损即刻发联动研判卡片；
      3. 美东收盘 16:15 ET 后自动执行当日 5m K 线保守判卷；
      4. 原子落盘 `data_cache/mark_t_watch_state.json`。
    """
    global _LAST_EOD_GRADE_CHECK_TS
    _load_dotenv_if_needed()
    cid = str(channel_id or os.environ.get("DISCORD_MARK_CHANNEL_ID") or DEFAULT_MARK_CHANNEL_ID).strip()
    tok = str(bot_token if bot_token is not None else os.environ.get("DISCORD_BOT_TOKEN") or "").strip()
    if not tok or not cid:
        return {"ok": False, "reason": "missing_token_or_channel", "ingested": 0, "alerts": []}

    try:
        import mark_distill_logger as _mdl
    except Exception:
        _mdl = None

    s_path = samples_path or (_mdl.DEFAULT_SAMPLES_PATH if _mdl else "")
    o_path = outcomes_path or (_mdl.DEFAULT_OUTCOMES_PATH if _mdl else "")

    state = _load_json_safe(state_path)
    if not isinstance(state.get("items"), dict):
        state["items"] = {}

    live_quotes = _load_json_safe(live_quotes_path)
    snapshot = _load_json_safe(snapshot_path)

    last_msg_id = state.get("last_message_id")
    ingested_count = 0
    distill_logged_count = 0
    eod_graded_count = 0
    state_dirty = False

    # 1) 同步频道最新用户消息
    try:
        msgs = fetch_new_channel_messages(cid, tok, after_message_id=last_msg_id, limit=10)
    except Exception as e:
        msgs = []
        print(f"  [!] Mark哨兵拉取频道消息异常: {e}")

    for m in msgs:
        mid = str(m.get("id") or "").strip()
        if mid:
            state["last_message_id"] = mid
            state_dirty = True
        author = m.get("author") or {}
        if author.get("bot"):
            continue
        content = str(m.get("content") or "").strip()
        if not content:
            continue

        cmd = parse_channel_command(content)
        if cmd:
            if cmd["cmd"] == "clear":
                state["items"] = {}
                state_dirty = True
                try:
                    send_channel_embed(
                        cid, tok,
                        {
                            "title": "🧹 Mark 盯盘清单已清空",
                            "description": "所有标的点位监控已停止。重新粘贴点位即可再次启动 24H 盯盘。",
                            "color": 0x64748B,
                        },
                    )
                except Exception:
                    pass
            elif cmd["cmd"] == "remove":
                removed = []
                for rtk in cmd["tickers"]:
                    if rtk in state["items"]:
                        del state["items"][rtk]
                        removed.append(rtk)
                        state_dirty = True
                try:
                    send_channel_embed(
                        cid, tok,
                        {
                            "title": "🗑️ 已移除监控标的" if removed else "ℹ️ 未找到对应标的",
                            "description": (
                                f"已移除：`{', '.join(removed)}`，当前剩余 {len(state['items'])} 只。"
                                if removed
                                else f"当前盯盘清单中不包含 `{', '.join(cmd['tickers'])}`。"
                            ),
                            "color": 0x64748B,
                        },
                    )
                except Exception:
                    pass
            elif cmd["cmd"] == "list":
                psnaps = {
                    tk: resolve_live_price_for_ticker(tk, live_quotes, snapshot, ext_fetcher=ext_fetcher)
                    for tk in state["items"]
                }
                embed = build_confirmation_embed(
                    state,
                    {"replaced_old": False, "updated_tickers": [], "price_snapshots": psnaps},
                    snapshot,
                    title_override=f"📋 当前 Mark 24H 盯盘清单（共 {len(state['items'])} 只）",
                )
                try:
                    send_channel_embed(cid, tok, embed)
                except Exception:
                    pass
            elif cmd["cmd"] == "distill_stats" and _mdl is not None:
                try:
                    _g_kwargs = {"samples_path": s_path, "outcomes_path": o_path, "now_ts": now_ts}
                    if bars_5m_fetcher is not None:
                        _g_kwargs["bars_5m_fetcher"] = bars_5m_fetcher
                    _mdl.grade_due_samples(**_g_kwargs)
                except Exception as e:
                    print(f"  [!] Mark蒸馏按需判卷异常: {e}")
                try:
                    stats = _mdl.compute_distill_statistics(samples_path=s_path, outcomes_path=o_path)
                    embed = _mdl.build_distill_stats_embed(stats)
                    send_channel_embed(cid, tok, embed)
                except Exception as e:
                    print(f"  [!] Mark蒸馏统计回复失败: {e}")
            continue

        parsed = parse_mark_message(content)
        if parsed:
            prev_watch_tks = set((state.get("items") or {}).keys())
            state, merge_meta = merge_watchlist_entries(
                state, parsed, live_quotes, snapshot, now_ts=now_ts, ext_fetcher=ext_fetcher
            )
            ingested_count += len(parsed)
            state_dirty = True

            # 冻结 T0 完整案发现场（纯追加 JSONL，盘中局部改价自动补全合并后点位并记录版本号）
            if _mdl is not None and s_path:
                try:
                    merged_for_log: List[Dict[str, Any]] = []
                    for p_it in parsed:
                        tk = p_it["ticker"]
                        cur_w = (state.get("items") or {}).get(tk) or {}
                        merged_for_log.append({
                            "ticker": tk,
                            "buy": cur_w.get("buy") if cur_w.get("buy") is not None else p_it.get("buy"),
                            "sell": cur_w.get("sell") if cur_w.get("sell") is not None else p_it.get("sell"),
                            "stop": cur_w.get("stop") if cur_w.get("stop") is not None else p_it.get("stop"),
                            "raw_line": p_it.get("raw_line") or "",
                        })
                    _log_kwargs = {
                        "parsed_items": merged_for_log,
                        "live_quotes": live_quotes,
                        "snapshot": snapshot,
                        "price_snapshots": merge_meta.get("price_snapshots"),
                        "samples_path": s_path,
                        "now_ts": now_ts,
                        "existing_watch_tickers": set() if merge_meta.get("replaced_old") else prev_watch_tks,
                    }
                    if daily_bars_fetcher is not None:
                        _log_kwargs["daily_bars_fetcher"] = daily_bars_fetcher
                    logged = _mdl.log_t0_samples(**_log_kwargs)
                    distill_logged_count += len(logged)
                except Exception as e:
                    print(f"  [!] Mark蒸馏 T0 冻结异常（不影响实盘盯盘）: {e}")

            embed = build_confirmation_embed(state, merge_meta, snapshot)
            try:
                send_channel_embed(cid, tok, embed)
            except Exception as e:
                print(f"  [!] Mark哨兵发送确认卡片失败: {e}")

    # 2) 24H 轮询检查价格触发
    alerts = evaluate_watch_triggers(
        state, live_quotes, snapshot, now_ts=now_ts, ext_fetcher=ext_fetcher
    )
    if state.pop("_ext_price_dirty", False):
        state_dirty = True
    sent_alerts: List[Dict[str, Any]] = []
    if alerts:
        state_dirty = True
        for al in alerts:
            embed = build_trigger_embed(al)
            try:
                ok = send_channel_embed(cid, tok, embed)
                if ok:
                    sent_alerts.append(al)
            except Exception as e:
                print(f"  [!] Mark哨兵发送触发提醒失败 ({al.get('ticker')}): {e}")

    # 3) 美东收盘 16:15 ET 自动判卷（节流每 5 分钟检查一次，幂等去重）
    if _mdl is not None and s_path and o_path:
        now_t_chk = float(now_ts if now_ts is not None else time.time())
        if force_eod_check or (now_t_chk - _LAST_EOD_GRADE_CHECK_TS) >= _EOD_GRADE_CHECK_INTERVAL_SEC:
            _LAST_EOD_GRADE_CHECK_TS = now_t_chk
            try:
                _g_kwargs = {"samples_path": s_path, "outcomes_path": o_path, "now_ts": now_ts}
                if bars_5m_fetcher is not None:
                    _g_kwargs["bars_5m_fetcher"] = bars_5m_fetcher
                newly_graded = _mdl.grade_due_samples(**_g_kwargs)
                eod_graded_count = len(newly_graded)
                if newly_graded:
                    stats = _mdl.compute_distill_statistics(samples_path=s_path, outcomes_path=o_path)
                    eod_emb = _mdl.build_distill_stats_embed(stats)
                    eod_emb["title"] = f"📊 Mark 收盘自动判卷完成（新增 {eod_graded_count} 条）"
                    try:
                        send_channel_embed(cid, tok, eod_emb)
                    except Exception as e:
                        print(f"  [!] Mark收盘判卷汇总发送失败: {e}")
            except Exception as e:
                print(f"  [!] Mark收盘自动判卷异常: {e}")

    if state_dirty:
        try:
            _save_json_atomic(state_path, state)
        except Exception as e:
            print(f"  [!] Mark哨兵落盘状态失败: {e}")

    return {
        "ok": True,
        "ingested": ingested_count,
        "distill_logged": distill_logged_count,
        "eod_graded": eod_graded_count,
        "watched_count": len(state.get("items") or {}),
        "alerts": alerts,
        "sent_count": len(sent_alerts),
    }


def start_mark_sentinel_thread(interval_sec: int = 15) -> bool:
    """在雷达主守护进程内启动 15 秒极速 Mark 24H 盯盘守护线程（单实例防重入）。"""
    global _THREAD_STARTED
    with _THREAD_LOCK:
        if _THREAD_STARTED:
            return False
        _THREAD_STARTED = True

    sleep_s = max(8, int(interval_sec or 15))

    def _loop():
        print(f"  [+] 🎯 Mark 正T 24H 盯盘哨兵线程已启动 (每 {sleep_s}s 轮询 #mark提示 + 实时价格)")
        while True:
            try:
                run_mark_sentinel_once()
            except Exception as e:
                print(f"  [!] Mark哨兵单轮异常（自动续跑）: {e}")
            time.sleep(sleep_s)

    th = threading.Thread(target=_loop, name="mark-t-24h-sentinel", daemon=True)
    th.start()
    return True
