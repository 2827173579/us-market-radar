# -*- coding: utf-8 -*-
"""
美股 23/5 全天候交易独立时钟状态机 (us_session_23x5.py)
======================================================
自 2026-12-06 21:00 ET 起正式生效的美股 23/5 交易时钟（全美东 America/New_York 基准，
自动兼容冬/夏令时与 NYSE/NASDAQ 法定休市及半日市日历，含 2026-12-24 13:00 ET 提前收盘 /
17:00 ET 盘后结束与 2026-12-25 圣诞休市）：

6 个标准状态：
  - MAINTENANCE_PAUSE : 周一至周四 20:00-21:00 ET（每日 1 小时清算维护停盘）
  - OVERNIGHT_23X5    : 周日至周四 21:00-04:00 ET（03:55-04:00 ET 标记 is_handover_buffer=True）
  - PRE_MARKET        : 交易日 04:00-09:30 ET
  - REGULAR           : 交易日 09:30-16:00 ET（半日市 09:30-13:00 ET）
  - AFTER_HOURS       : 交易日 16:00-20:00 ET（半日市 13:00-17:00 ET）
  - WEEKEND_CLOSED    : 周五 20:00 ET（半日市 17:00 ET）至周日 21:00 ET，以及法定节假日

纯只读无副作用模块，绝不触碰任何策略参数或生产账本。
"""

from __future__ import annotations

import math
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    ET_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET_TZ = timezone(timedelta(hours=-5))

import us_market_calendar as _umc

# 6 个规范状态常量
STATE_MAINTENANCE_PAUSE = "MAINTENANCE_PAUSE"
STATE_OVERNIGHT_23X5 = "OVERNIGHT_23X5"
STATE_PRE_MARKET = "PRE_MARKET"
STATE_REGULAR = "REGULAR"
STATE_AFTER_HOURS = "AFTER_HOURS"
STATE_WEEKEND_CLOSED = "WEEKEND_CLOSED"

ALL_STATES = (
    STATE_MAINTENANCE_PAUSE,
    STATE_OVERNIGHT_23X5,
    STATE_PRE_MARKET,
    STATE_REGULAR,
    STATE_AFTER_HOURS,
    STATE_WEEKEND_CLOSED,
)

# 美东分钟常量
OVERNIGHT_OPEN_MIN = 21 * 60          # 21:00 ET
MAINTENANCE_START_MIN = 20 * 60       # 20:00 ET
PRE_MARKET_OPEN_MIN = 4 * 60          # 04:00 ET
HANDOVER_BUFFER_START_MIN = 3 * 60 + 55  # 03:55 ET
REGULAR_OPEN_MIN = 9 * 60 + 30        # 09:30 ET

STATE_BADGE_CN: Dict[str, str] = {
    STATE_MAINTENANCE_PAUSE: "🛠️ 维护休市",
    STATE_OVERNIGHT_23X5: "🌙 官方夜盘 23/5",
    STATE_PRE_MARKET: "🌅 盘前交易",
    STATE_REGULAR: "🟢 常规盘中",
    STATE_AFTER_HOURS: "🌆 盘后交易",
    STATE_WEEKEND_CLOSED: "☕ 周末/节假日休市",
}

STATE_SHORT_CN: Dict[str, str] = {
    STATE_MAINTENANCE_PAUSE: "维护休市",
    STATE_OVERNIGHT_23X5: "官方夜盘 23/5",
    STATE_PRE_MARKET: "盘前",
    STATE_REGULAR: "常规盘",
    STATE_AFTER_HOURS: "盘后",
    STATE_WEEKEND_CLOSED: "休市",
}


def to_et(dt_et: Optional[datetime] = None) -> datetime:
    """将任意 datetime（或 None）统一规范化为带 America/New_York 时区的 datetime。"""
    if dt_et is None:
        return datetime.now(ET_TZ)
    if dt_et.tzinfo is None:
        try:
            return dt_et.replace(tzinfo=ET_TZ)
        except Exception:
            return dt_et
    return dt_et.astimezone(ET_TZ)


def _prev_trading_day(d: date) -> date:
    cur = d - timedelta(days=1)
    for _ in range(10):
        if _umc.is_us_trading_day(cur):
            return cur
        cur -= timedelta(days=1)
    return cur


def _next_trading_day(d: date) -> date:
    cur = d + timedelta(days=1)
    for _ in range(10):
        if _umc.is_us_trading_day(cur):
            return cur
        cur += timedelta(days=1)
    return cur


def _has_overnight_opening_tonight(d: date) -> bool:
    """判断自然日 `d` 晚间 21:00 ET 是否开启次日官方 23/5 夜盘（要求次日为美股交易日）。"""
    return _umc.is_us_trading_day(d + timedelta(days=1))


def resolve_us_trade_date_et(dt_et: Optional[datetime] = None) -> str:
    """
    统一美股 23/5 交易日归属函数 (返回 YYYY-MM-DD)：
      - 21:00 ET 起正式切入下一个美股交易日（前提次日为美股交易日，如周日 21:00 ET 归属周一；
        周一至周四 21:00 ET 归属次日；周日 20:59 ET 仍归属上一交易日周五）。
      - 交易日 00:00-20:59 ET 归属当日；
      - 周末/节假日（未到 21:00 ET 开启次日夜盘前）归属最近一个已完成交易日。
    """
    et = to_et(dt_et)
    d = et.date()
    et_min = et.hour * 60 + et.minute

    # 21:00 ET 起若次日为美股交易日，正式切入下一个美股交易日
    if et_min >= OVERNIGHT_OPEN_MIN and _has_overnight_opening_tonight(d):
        return (d + timedelta(days=1)).strftime("%Y-%m-%d")

    # 当日是美股交易日（00:00 ~ 20:59 ET，含 20:00-21:00 维护停盘，仍归属当日）
    if _umc.is_us_trading_day(d):
        return d.strftime("%Y-%m-%d")

    # 其余休市时段（周六全天、周日 <21:00 ET、全天节假日 <21:00 ET）归属上一交易日
    return _prev_trading_day(d).strftime("%Y-%m-%d")


def _classify_state_only(et: datetime) -> Tuple[str, bool, bool]:
    """
    内部核心判定，返回 (state, is_handover_buffer, is_holiday_weekday)。
    """
    d = et.date()
    et_min = et.hour * 60 + et.minute
    is_trading = _umc.is_us_trading_day(d)
    is_hol_wd = _umc.is_us_market_holiday(d)

    # 1) 晚间 21:00-24:00 ET：若次日为美股交易日 -> OVERNIGHT_23X5；否则 -> WEEKEND_CLOSED
    if et_min >= OVERNIGHT_OPEN_MIN:
        if _has_overnight_opening_tonight(d):
            return STATE_OVERNIGHT_23X5, False, False
        return STATE_WEEKEND_CLOSED, False, is_hol_wd

    # 2) 非交易日（周末或全天法定假日）00:00-20:59 ET -> WEEKEND_CLOSED
    if not is_trading:
        return STATE_WEEKEND_CLOSED, False, is_hol_wd

    # 3) 当日为美股交易日（00:00-20:59 ET）
    close_min = _umc.get_us_market_close_minutes(d)        # 16:00 (960) 或半日市 13:00 (780)
    ah_end_min = _umc.get_us_after_hours_end_minutes(d)    # 20:00 (1200) 或半日市 17:00 (1020)

    if et_min < PRE_MARKET_OPEN_MIN:
        is_buf = HANDOVER_BUFFER_START_MIN <= et_min < PRE_MARKET_OPEN_MIN
        return STATE_OVERNIGHT_23X5, is_buf, False

    if PRE_MARKET_OPEN_MIN <= et_min < REGULAR_OPEN_MIN:
        return STATE_PRE_MARKET, False, False

    if REGULAR_OPEN_MIN <= et_min < close_min:
        return STATE_REGULAR, False, False

    if close_min <= et_min < ah_end_min:
        return STATE_AFTER_HOURS, False, False

    # ah_end_min <= et_min < 21:00 ET
    # - 正常周一至周四 (ah_end=20:00 且次日为交易日)：20:00-21:00 ET 为每日 1 小时清算维护停盘
    # - 周五盘后结束 (>=20:00 / 半日市 >=17:00) 或 平安夜 12-24 盘后结束 (>=17:00，次日圣诞休市)：进入 WEEKEND_CLOSED
    if _has_overnight_opening_tonight(d):
        return STATE_MAINTENANCE_PAUSE, False, False
    return STATE_WEEKEND_CLOSED, False, False


def _next_transition(et: datetime, cur_state: str) -> Tuple[str, datetime]:
    """计算当前状态结束并切换至下一状态的精确美东时刻。"""
    d = et.date()
    et_min = et.hour * 60 + et.minute

    def _at(day_obj: date, minutes: int) -> datetime:
        h, m = divmod(minutes, 60)
        return datetime(day_obj.year, day_obj.month, day_obj.day, h, m, 0, tzinfo=ET_TZ)

    if cur_state == STATE_OVERNIGHT_23X5:
        if et_min >= OVERNIGHT_OPEN_MIN:
            return STATE_PRE_MARKET, _at(d + timedelta(days=1), PRE_MARKET_OPEN_MIN)
        return STATE_PRE_MARKET, _at(d, PRE_MARKET_OPEN_MIN)

    if cur_state == STATE_PRE_MARKET:
        return STATE_REGULAR, _at(d, REGULAR_OPEN_MIN)

    if cur_state == STATE_REGULAR:
        return STATE_AFTER_HOURS, _at(d, _umc.get_us_market_close_minutes(d))

    if cur_state == STATE_AFTER_HOURS:
        ah_end = _umc.get_us_after_hours_end_minutes(d)
        nxt_st = STATE_MAINTENANCE_PAUSE if _has_overnight_opening_tonight(d) else STATE_WEEKEND_CLOSED
        return nxt_st, _at(d, ah_end)

    if cur_state == STATE_MAINTENANCE_PAUSE:
        return STATE_OVERNIGHT_23X5, _at(d, OVERNIGHT_OPEN_MIN)

    # STATE_WEEKEND_CLOSED：向后查找最近的 21:00 ET 开盘时刻（次日为交易日）
    probe = d
    for _ in range(10):
        cand_open = _at(probe, OVERNIGHT_OPEN_MIN)
        if cand_open > et and _has_overnight_opening_tonight(probe):
            return STATE_OVERNIGHT_23X5, cand_open
        probe += timedelta(days=1)
    nxt_td = _next_trading_day(d)
    return STATE_OVERNIGHT_23X5, _at(nxt_td - timedelta(days=1), OVERNIGHT_OPEN_MIN)


def _fmt_countdown_cn(seconds: int, next_state: str) -> str:
    sec = max(0, int(seconds))
    nxt_lbl = STATE_SHORT_CN.get(next_state, next_state)
    hours, rem = divmod(sec, 3600)
    mins = rem // 60
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"距{nxt_lbl} {days}天{rem_h}时"
    if hours > 0:
        return f"距{nxt_lbl} {hours}时{mins}分"
    return f"距{nxt_lbl} {max(1, mins)}分"


def get_us_session_23x5_info(dt_et: Optional[datetime] = None) -> Dict[str, Any]:
    """
    返回完整的美股 23/5 时段元数据（含 6 状态、交接缓冲、维护静默标志、交易日归属、
    中文状态徽章、半日市标识及距离下一时段倒计时）。
    """
    et = to_et(dt_et)
    d = et.date()
    state, is_handover_buffer, is_holiday_wd = _classify_state_only(et)
    trade_date_et = resolve_us_trade_date_et(et)
    td_obj = datetime.strptime(trade_date_et, "%Y-%m-%d").date()

    is_early_close = _umc.is_us_early_close_day(td_obj)
    close_min = _umc.get_us_market_close_minutes(td_obj)
    ah_end_min = _umc.get_us_after_hours_end_minutes(td_obj)

    next_state, next_dt = _next_transition(et, state)
    sec_to_next = max(0, int((next_dt - et).total_seconds()))

    if state == STATE_WEEKEND_CLOSED:
        badge_cn = "🏖️ 节假日休市" if is_holiday_wd else "☕ 周末休市"
    elif state == STATE_OVERNIGHT_23X5 and is_handover_buffer:
        badge_cn = "🌙 官方夜盘 23/5 (交接缓冲)"
    else:
        badge_cn = STATE_BADGE_CN[state]

    # 兼容既有模块的 legacy_session_code（如 test_us_early_close / sr_touch_diagnostics）
    if state == STATE_AFTER_HOURS:
        legacy_code = "POST_MARKET"
    elif state == STATE_WEEKEND_CLOSED:
        legacy_code = "HOLIDAY" if is_holiday_wd else "WEEKEND"
    else:
        legacy_code = state  # REGULAR / PRE_MARKET / OVERNIGHT_23X5 / MAINTENANCE_PAUSE

    return {
        "state": state,
        "legacy_session_code": legacy_code,
        "badge_cn": badge_cn,
        "short_cn": STATE_SHORT_CN[state],
        "is_handover_buffer": bool(is_handover_buffer),
        "is_us_alert_muted": bool(state == STATE_MAINTENANCE_PAUSE or is_handover_buffer),
        "is_extended_us": bool(state in (STATE_OVERNIGHT_23X5, STATE_PRE_MARKET, STATE_AFTER_HOURS)),
        "is_holiday": bool(is_holiday_wd),
        "is_early_close": bool(is_early_close),
        "close_min": close_min,
        "after_hours_end_min": ah_end_min,
        "close_et": f"{close_min // 60:02d}:{close_min % 60:02d}",
        "after_hours_end_et": f"{ah_end_min // 60:02d}:{ah_end_min % 60:02d}",
        "trade_date_et": trade_date_et,
        "now_et_str": et.strftime("%Y-%m-%d %H:%M:%S"),
        "next_state": next_state,
        "next_state_cn": STATE_SHORT_CN.get(next_state, next_state),
        "next_transition_et": next_dt.strftime("%Y-%m-%d %H:%M:%S"),
        "seconds_to_next": sec_to_next,
        "countdown_cn": _fmt_countdown_cn(sec_to_next, next_state),
    }


def is_us_alert_muted_now(dt_et: Optional[datetime] = None) -> Tuple[bool, str]:
    """
    维护期静默护盾：
      - MAINTENANCE_PAUSE (周一至周四 20:00-21:00 ET) -> (True, "MAINTENANCE_PAUSE")
      - OVERNIGHT_23X5 交接缓冲 (03:55-04:00 ET) -> (True, "HANDOVER_BUFFER")
      - 其余时段 -> (False, "")
    注意：纯加密 BTC-USD 不受此美股护盾影响。
    """
    info = get_us_session_23x5_info(dt_et)
    if info["state"] == STATE_MAINTENANCE_PAUSE:
        return True, "MAINTENANCE_PAUSE"
    if info["is_handover_buffer"]:
        return True, "HANDOVER_BUFFER"
    return False, ""


def _sf(val: Any) -> Optional[float]:
    try:
        if val is None or val == "" or isinstance(val, bool):
            return None
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except Exception:
        return None


def extract_us_session_5m_ranges(
    bars_5m: Iterable[Dict[str, Any]],
    trade_date_et: str,
) -> Dict[str, Any]:
    """
    严格隔离美股 23/5 各时段 5m K 线，杜绝夜盘插针污染盘前与常规盘指标：
      - ONH / ONL / overnight_vol : 严格取 (trade_date_et - 1d) 21:00-24:00 ET 与 trade_date_et 00:00-04:00 ET；
                                    若免费数据源无夜盘 bar 则优雅降级返回 None / None / 0.0，严禁报错。
      - PMH / PML                 : 严格仅取 trade_date_et 的 04:00 <= t < 09:30 ET。
      - rth_bars                  : 严格仅取 trade_date_et 的 09:30 <= t < close_min (16:00 / 半日市 13:00 ET)。
    每根 bar 支持字段：ts (unix epoch) 或 dt_et (datetime) 或 time_et + date，以及 high/low/close/volume (大小写兼容)。
    """
    td_obj = datetime.strptime(str(trade_date_et), "%Y-%m-%d").date()
    prev_cal_date = (td_obj - timedelta(days=1)).strftime("%Y-%m-%d")
    close_min = _umc.get_us_market_close_minutes(td_obj)

    on_highs: List[float] = []
    on_lows: List[float] = []
    on_vol = 0.0
    pm_highs: List[float] = []
    pm_lows: List[float] = []
    rth_bars: List[Dict[str, Any]] = []

    for b in (bars_5m or []):
        if not isinstance(b, dict):
            continue
        dt_obj: Optional[datetime] = None
        if isinstance(b.get("dt_et"), datetime):
            dt_obj = to_et(b["dt_et"])
        elif b.get("ts") is not None:
            ts_v = _sf(b.get("ts"))
            if ts_v is not None:
                dt_obj = datetime.fromtimestamp(ts_v, tz=ET_TZ)
        elif b.get("date") and b.get("time_et"):
            try:
                dt_obj = datetime.strptime(f"{b['date']} {b['time_et']}", "%Y-%m-%d %H:%M").replace(tzinfo=ET_TZ)
            except Exception:
                dt_obj = None
        if dt_obj is None:
            continue

        d_str = dt_obj.strftime("%Y-%m-%d")
        hm = dt_obj.hour * 60 + dt_obj.minute
        h = _sf(b.get("high") if "high" in b else b.get("High"))
        l = _sf(b.get("low") if "low" in b else b.get("Low"))
        v = _sf(b.get("volume") if "volume" in b else b.get("Volume")) or 0.0
        if h is None or l is None or h <= 0 or l <= 0 or h < l:
            continue

        # 1) 官方夜盘 23/5：前自然日 21:00-24:00 ET 或 当交易日 00:00-04:00 ET
        if (d_str == prev_cal_date and hm >= OVERNIGHT_OPEN_MIN) or (d_str == trade_date_et and hm < PRE_MARKET_OPEN_MIN):
            on_highs.append(h)
            on_lows.append(l)
            on_vol += max(0.0, v)
        # 2) 盘前交易：严格仅当交易日 04:00 <= hm < 09:30 ET
        elif d_str == trade_date_et and PRE_MARKET_OPEN_MIN <= hm < REGULAR_OPEN_MIN:
            pm_highs.append(h)
            pm_lows.append(l)
        # 3) 常规盘中：严格仅当交易日 09:30 <= hm < close_min (16:00 或半日市 13:00 ET)
        elif d_str == trade_date_et and REGULAR_OPEN_MIN <= hm < close_min:
            rth_bars.append(b)

    return {
        "trade_date_et": trade_date_et,
        "onh": round(max(on_highs), 4) if on_highs else None,
        "onl": round(min(on_lows), 4) if on_lows else None,
        "overnight_vol": round(on_vol, 2) if on_highs else 0.0,
        "overnight_bar_count": len(on_highs),
        "pmh": round(max(pm_highs), 4) if pm_highs else None,
        "pml": round(min(pm_lows), 4) if pm_lows else None,
        "premarket_bar_count": len(pm_highs),
        "rth_bars": rth_bars,
        "rth_bar_count": len(rth_bars),
    }
