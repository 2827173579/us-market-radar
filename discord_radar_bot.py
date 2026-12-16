# -*- coding: utf-8 -*-
"""
独立外挂模块：Discord 双向交互机器人 (discord_radar_bot.py)

设计红线：
1. 物理隔离与零 API 压力：严禁调用 Yahoo / Finnhub / Jin10 等外部行情接口，只从本地只读快照
   `data_cache/latest_radar_snapshot.json` 与只读账本 `data_cache/signal_ledger.json` 毫秒级响应。
2. 零硬编码凭证：严格从 `.env` 或环境变量读取 `DISCORD_BOT_TOKEN` 与可选的 `DISCORD_GUILD_ID`。
3. 纯函数可测：所有检索、模糊匹配与 Embed 卡片构建均抽离为无网关依赖的纯函数。
"""

import asyncio
import difflib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import signal_ledger
except Exception:
    signal_ledger = None

try:
    import ai_commentary_engine
except Exception:
    ai_commentary_engine = None

try:
    import copy_trade_engine
except Exception:
    copy_trade_engine = None

try:
    import copy_trade_kol_engine
except Exception:
    copy_trade_kol_engine = None

try:
    import discord_defensive_formatter
except Exception:
    discord_defensive_formatter = None

try:
    import discord_zenoview_bridge
except Exception:
    discord_zenoview_bridge = None

try:
    import discord
    from discord import app_commands
    _DISCORD_PY_AVAILABLE = True
except Exception:
    discord = None
    app_commands = None
    _DISCORD_PY_AVAILABLE = False


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ENV_PATH = os.path.join(BASE_DIR, ".env")
DEFAULT_SNAPSHOT_PATH = os.path.join(BASE_DIR, "data_cache", "latest_radar_snapshot.json")
DEFAULT_LEDGER_PATH = os.path.join(BASE_DIR, "data_cache", "signal_ledger.json")
DEFAULT_COPY_LEDGER_PATH = os.path.join(BASE_DIR, "data_cache", "copy_trade_ledger.json")
DEFAULT_KOL_COPY_LEDGER_PATH = os.path.join(BASE_DIR, "data_cache", "copy_trade_ledger_kol.json")
DEFAULT_MARK_WATCH_PATH = os.path.join(BASE_DIR, "data_cache", "mark_t_watch_state.json")
DEFAULT_LIVE_QUOTES_PATH = os.path.join(BASE_DIR, "data_cache", "live_quotes.json")
BOT_COOLDOWN_SECONDS = 3.0
CHECK_COOLDOWN_SECONDS = 4.0
AICHAT_COOLDOWN_SECONDS = 5.0
AICHAT_DAILY_LIMIT = 500
AICHAT_MAX_QUESTION_LEN = 800
AICHAT_MAX_ANSWER_CHARS = 800

PUBLIC_GUILD_ALLOWED_COMMANDS = frozenset({"check", "vix", "def", "top5", "tech5", "temp", "mark", "aichat"})
PRIVATE_ONLY_COMMANDS = frozenset({"ledger", "copy", "ai", "resonance", "brief"})
PRIVATE_GUILD_DENY_MSG = "🔒 该命令为管理员主群私有数据，当前服务器未开放。"


def parse_guild_id_list(raw: str) -> List[str]:
    """解析逗号/分号/空白分隔的 Discord Guild ID 列表，仅保留纯数字且保序去重。"""
    out: List[str] = []
    seen = set()
    for part in re.split(r"[\s,;]+", str(raw or "").strip()):
        gid = part.strip()
        if gid and gid.isdigit() and gid not in seen:
            seen.add(gid)
            out.append(gid)
    return out

_AICHAT_DAILY_LOCK = threading.Lock()
_AICHAT_DAILY_STATE: Dict[str, Any] = {"date_kst": "", "count": 0}


def _current_kst_date_str() -> str:
    try:
        from zoneinfo import ZoneInfo
        kst_tz = ZoneInfo("Asia/Seoul")
    except Exception:
        from datetime import timedelta
        kst_tz = timezone(timedelta(hours=9))
    return datetime.now(kst_tz).strftime("%Y-%m-%d")


def reset_aichat_daily_quota() -> None:
    """仅供单元测试重置 /aichat 每日计数。"""
    with _AICHAT_DAILY_LOCK:
        _AICHAT_DAILY_STATE["date_kst"] = ""
        _AICHAT_DAILY_STATE["count"] = 0


def _consume_aichat_daily_quota(daily_limit: int = AICHAT_DAILY_LIMIT) -> Tuple[bool, int, int, str]:
    """按 KST 自然日统计并原子扣减全群 /aichat 配额，返回 (allowed, used, limit, date_kst)。"""
    lim = max(1, int(daily_limit))
    today = _current_kst_date_str()
    with _AICHAT_DAILY_LOCK:
        if _AICHAT_DAILY_STATE.get("date_kst") != today:
            _AICHAT_DAILY_STATE["date_kst"] = today
            _AICHAT_DAILY_STATE["count"] = 0
        cur = int(_AICHAT_DAILY_STATE.get("count") or 0)
        if cur >= lim:
            return False, cur, lim, today
        _AICHAT_DAILY_STATE["count"] = cur + 1
        return True, cur + 1, lim, today


def _refund_aichat_daily_quota(date_kst: str) -> None:
    """当 DeepSeek 请求失败时不消耗全群每日额度。"""
    with _AICHAT_DAILY_LOCK:
        if _AICHAT_DAILY_STATE.get("date_kst") == date_kst and int(_AICHAT_DAILY_STATE.get("count") or 0) > 0:
            _AICHAT_DAILY_STATE["count"] = int(_AICHAT_DAILY_STATE["count"]) - 1

# 终端编码与实时行缓冲适配 (Windows PowerShell / CMD)
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass


BUILTIN_TICKER_ALIASES: Dict[str, List[str]] = {
    "xau": ["XAUUSD", "GLD"],
    "xauusd": ["XAUUSD"],
    "gold": ["XAUUSD", "GLD"],
    "黄金": ["XAUUSD", "GLD"],
    "金价": ["XAUUSD", "GLD"],
    "伦敦金": ["XAUUSD", "GLD"],
    "现货黄金": ["XAUUSD", "GLD"],
    "btc": ["BTC-USD"],
    "btcusd": ["BTC-USD"],
    "btc-usd": ["BTC-USD"],
    "bitcoin": ["BTC-USD"],
    "比特币": ["BTC-USD"],
    "大饼": ["BTC-USD"],
    "qqq": ["QQQ"],
    "nasdaq": ["QQQ"],
    "纳指": ["QQQ", "SQQQ"],
    "纳斯达克": ["QQQ", "SQQQ"],
    "做空纳指": ["SQQQ"],
    "spy": ["SPY"],
    "sp500": ["SPY"],
    "标普": ["SPY"],
    "大盘": ["SPY", "QQQ"],
    "dia": ["DIA"],
    "道指": ["DIA"],
    "道琼斯": ["DIA"],
    "iwm": ["IWM"],
    "罗素": ["IWM"],
    "小盘": ["IWM"],
    "soxl": ["SOXL"],
    "半导体": ["SOXL", "SMH", "SOXX", "SOXS"],
    "费半": ["SOXL", "SOXX", "SMH"],
    "芯片": ["NVDA", "SOXL", "SMH", "AMD"],
    "做空半导体": ["SOXS"],
    "koru": ["KORU"],
    "kospi": ["KOSPI"],
    "ks11": ["KOSPI"],
    "^ks11": ["KOSPI"],
    "韩国综指": ["KOSPI", "KORU"],
    "韩国指数": ["KOSPI", "KORU"],
    "韩股": ["KOSPI", "KORU"],
    "韩国": ["KOSPI", "KORU"],
    "igv": ["IGV"],
    "软件": ["IGV", "MSFT", "NOW"],
    "tlt": ["TLT"],
    "美债": ["TLT"],
    "国债": ["TLT"],
    "gld": ["GLD"],
    "vixy": ["VIXY"],
    "恐慌": ["VIXY"],
    "恐慌指数": ["VIXY"],
    "sqqq": ["SQQQ"],
    "soxs": ["SOXS"],
    "nvda": ["NVDA"],
    "英伟达": ["NVDA"],
    "老黄": ["NVDA"],
    "tsla": ["TSLA"],
    "特斯拉": ["TSLA"],
    "aapl": ["AAPL"],
    "苹果": ["AAPL"],
    "msft": ["MSFT"],
    "微软": ["MSFT"],
    "googl": ["GOOGL"],
    "goog": ["GOOGL"],
    "谷歌": ["GOOGL"],
    "amzn": ["AMZN"],
    "亚马逊": ["AMZN"],
    "meta": ["META"],
    "脸书": ["META"],
    "tsm": ["TSM"],
    "台积电": ["TSM"],
    "amd": ["AMD"],
    "超微": ["AMD"],
    "avgo": ["AVGO"],
    "博通": ["AVGO"],
    "intc": ["INTC"],
    "英特尔": ["INTC"],
    "aehr": ["AEHR"],
    "艾尔测试": ["AEHR"],
    "mu": ["MU"],
    "美光": ["MU"],
    "pltr": ["PLTR"],
    "帕兰提尔": ["PLTR"],
    "asml": ["ASML"],
    "阿斯麦": ["ASML"],
    "ko": ["KO"],
    "可口可乐": ["KO"],
    "spcx": ["SPCX"],
    "spacex": ["SPCX"],
    "glw": ["GLW"],
    "康宁": ["GLW"],
    # V5.6 美股池新增 KSTR + 6 只亚太纯指数 + 10 只 A 股 ETF 中文与代码别名
    "kstr": ["KSTR"],
    "中国科技半导体": ["KSTR"],
    "中国半导体": ["KSTR"],
    "科创板美股": ["KSTR"],
    "^n225": ["^N225"],
    "n225": ["^N225"],
    "日经": ["^N225"],
    "日经225": ["^N225"],
    "日股": ["^N225"],
    "nikkei": ["^N225"],
    "^twii": ["^TWII"],
    "twii": ["^TWII"],
    "台股": ["^TWII"],
    "台湾加权": ["^TWII"],
    "加权指数": ["^TWII"],
    "^hsi": ["^HSI"],
    "hsi": ["^HSI"],
    "恒指": ["^HSI"],
    "恒生": ["^HSI"],
    "恒生指数": ["^HSI"],
    "港股": ["^HSI", "HSTECH"],
    "hstech": ["HSTECH"],
    "恒科": ["HSTECH"],
    "恒生科技": ["HSTECH"],
    "000688": ["000688"],
    "科创50": ["000688"],
    "科创板": ["000688", "KSTR"],
    "399006": ["399006"],
    "创业板": ["399006"],
    "创业板指": ["399006"],
    "创指": ["399006"],
    "512530": ["512530"],
    "沪深300红利": ["512530"],
    "沪深300红利etf": ["512530"],
    "红利etf": ["512530"],
    "512880": ["512880"],
    "证券etf": ["512880"],
    "证券etf国泰": ["512880"],
    "券商etf": ["512880"],
    "券商": ["512880"],
    "512800": ["512800"],
    "银行etf": ["512800"],
    "银行etf华宝": ["512800"],
    "银行": ["512800"],
    "512690": ["512690"],
    "酒etf": ["512690"],
    "白酒etf": ["512690"],
    "白酒": ["512690"],
    "159530": ["159530"],
    "机器人etf": ["159530"],
    "机器人etf易方达": ["159530"],
    "机器人": ["159530"],
    "159995": ["159995"],
    "芯片etf": ["159995"],
    "芯片etf华夏": ["159995"],
    "159562": ["159562"],
    "黄金股etf": ["159562"],
    "黄金股etf华夏": ["159562"],
    "黄金股": ["159562"],
    "588200": ["588200"],
    "科创芯片": ["588200"],
    "科创芯片etf": ["588200"],
    "科创芯片etf嘉实": ["588200"],
    "515880": ["515880"],
    "通信etf": ["515880"],
    "通信etf国泰": ["515880"],
    "通信": ["515880"],
    "588170": ["588170"],
    "科创半导体": ["588170"],
    "科创半导体etf": ["588170"],
    "科创半导体etf华夏": ["588170"],
}

FLAGSHIP_PREVIEW_ORDER: Tuple[str, ...] = (
    "SPY", "QQQ", "SOXL", "NVDA", "TSLA", "AAPL", "MSFT", "META",
    "AMD", "TSM", "AVGO", "AMZN", "GOOGL", "PLTR", "MU",
    "XAUUSD", "BTC-USD", "GLD", "TLT", "VIXY", "SQQQ", "SOXS",
)


def load_env_values(env_path: Optional[str] = None) -> Dict[str, str]:
    """安全加载 `.env` 键值对到进程环境（不覆盖已存在环境变量），绝不打印敏感值。"""
    target = os.path.abspath(env_path or DEFAULT_ENV_PATH)
    loaded: Dict[str, str] = {}
    if not os.path.exists(target):
        return loaded
    try:
        with open(target, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip("'\"")
                if k:
                    loaded[k] = v
                    if k not in os.environ:
                        os.environ[k] = v
    except Exception:
        return {}
    return loaded


_JSON_READ_CACHE_LOCK = threading.Lock()
_JSON_READ_CACHE: Dict[str, Tuple[int, int, Dict[str, Any]]] = {}


def _load_json_cached(path: str) -> Optional[Dict[str, Any]]:
    """按 (abs_path, mtime_ns, size) 内存缓存只读 JSON，避免高并发/autocomplete 重复磁盘反序列化。"""
    target = os.path.abspath(path)
    try:
        st = os.stat(target)
    except OSError:
        return None
    sig = (int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))), int(st.st_size))
    with _JSON_READ_CACHE_LOCK:
        cached = _JSON_READ_CACHE.get(target)
        if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
            return cached[2]
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    with _JSON_READ_CACHE_LOCK:
        _JSON_READ_CACHE[target] = (sig[0], sig[1], data)
    return data


def _load_live_quotes_safe(live_quotes_path: Optional[str] = None) -> Dict[str, Any]:
    """严格只读加载 10 秒实时跳价缓存 (`live_quotes.json`)，缺失或异常时返回空字典。"""
    data = _load_json_cached(live_quotes_path or DEFAULT_LIVE_QUOTES_PATH)
    return data if isinstance(data, dict) else {}


def load_radar_snapshot(snapshot_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """严格只读加载主雷达最新全市场快照 (`latest_radar_snapshot.json`)。"""
    data = _load_json_cached(snapshot_path or DEFAULT_SNAPSHOT_PATH)
    if isinstance(data, dict) and isinstance(data.get("tickers"), dict):
        return data
    return None


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except Exception:
        return None


def _fmt_price(val: Any, is_pts: bool = False, price_unit: str = "usd") -> str:
    fv = _opt_float(val)
    if fv is None or fv <= 0:
        return "--"
    unit = str(price_unit or "usd").lower()
    if unit == "cny":
        return f"¥{fv:.3f}"
    if is_pts or unit == "pts":
        return f"{fv:,.2f}"
    if fv >= 1000:
        return f"${fv:,.2f}"
    return f"${fv:.2f}"


def _combined_snapshot_items(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """合并美股主池与只读亚太/A股分区供 /check 检索（保持 snapshot['tickers'] 纯美股不变）。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(snapshot, dict):
        return out
    us_map = snapshot.get("tickers")
    if isinstance(us_map, dict):
        for k, v in us_map.items():
            if isinstance(v, dict):
                out[str(k).upper()] = v
    apac_map = snapshot.get("apac_ashare_items")
    if isinstance(apac_map, dict):
        for k, v in apac_map.items():
            ku = str(k).upper()
            if isinstance(v, dict) and ku not in out:
                out[ku] = v
    return out


def _fmt_pct(val: Any, digits: int = 2) -> str:
    fv = _opt_float(val)
    if fv is None:
        return "--"
    return f"{fv:+.{digits}f}%"


def _fmt_num(val: Any, digits: int = 2, suffix: str = "") -> str:
    fv = _opt_float(val)
    if fv is None:
        return "--"
    return f"{fv:.{digits}f}{suffix}"


def _build_footer_text(snapshot: Optional[Dict[str, Any]] = None) -> str:
    snap = snapshot if isinstance(snapshot, dict) else {}
    upd = str(snap.get("updated_at_et") or "").strip() or "等待快照更新"
    sess_name = str(snap.get("session_name") or snap.get("session_code") or "").strip()
    sess_part = f" ({sess_name})" if sess_name else ""
    return f"数据更新: {upd} ET{sess_part} · 仅作量化参考，不构成投资建议"


def _strip_bare_hr_lines(text: str) -> str:
    """防御性过滤任何单独成行的裸 `---`，确保 Discord 渲染洁净。"""
    lines = [ln for ln in str(text or "").splitlines() if ln.strip() != "---"]
    return "\n".join(lines).strip()


def search_ticker_candidates(
    query: str,
    snapshot: Optional[Dict[str, Any]],
    limit: int = 25,
) -> List[Dict[str, Any]]:
    """
    对 79 只监控池进行大小写不敏感、中文别名与容错模糊检索。
    """
    if not isinstance(snapshot, dict):
        return []
    tickers_map = _combined_snapshot_items(snapshot)
    if not tickers_map:
        return []

    raw_q = str(query or "").strip()
    max_n = max(1, min(25, int(limit)))

    if not raw_q:
        ordered: List[Dict[str, Any]] = []
        seen = set()
        for tk in FLAGSHIP_PREVIEW_ORDER:
            if tk in tickers_map and tk not in seen:
                seen.add(tk)
                it = tickers_map[tk]
                ordered.append({
                    "ticker": tk,
                    "name": str(it.get("name") or tk),
                    "cat": str(it.get("cat") or ""),
                    "score": 90.0,
                })
        for tk in sorted(tickers_map.keys()):
            if tk not in seen:
                it = tickers_map[tk]
                ordered.append({
                    "ticker": tk,
                    "name": str(it.get("name") or tk),
                    "cat": str(it.get("cat") or ""),
                    "score": 50.0,
                })
        return ordered[:max_n]

    ql = raw_q.lower()
    qu = raw_q.upper()

    # 构建别名加权表
    alias_bonus: Dict[str, float] = {}
    if ql in BUILTIN_TICKER_ALIASES:
        for idx, sym in enumerate(BUILTIN_TICKER_ALIASES[ql]):
            alias_bonus[sym.upper()] = max(alias_bonus.get(sym.upper(), 0.0), 95.0 - idx * 3.0)
    else:
        for a_key, syms in BUILTIN_TICKER_ALIASES.items():
            if ql in a_key or (len(a_key) >= 2 and a_key in ql):
                for idx, sym in enumerate(syms):
                    alias_bonus[sym.upper()] = max(alias_bonus.get(sym.upper(), 0.0), 66.0 - idx * 2.0)

    scored: List[Dict[str, Any]] = []
    for tk_raw, item in tickers_map.items():
        if not isinstance(item, dict):
            continue
        tk = str(tk_raw).upper()
        name = str(item.get("name") or tk)
        sub = str(item.get("sub") or "")
        cat = str(item.get("cat") or "")
        name_l = name.lower()
        sub_l = sub.lower()
        cat_l = cat.lower()

        score = alias_bonus.get(tk, 0.0)
        if tk == qu:
            score = max(score, 100.0)
        elif tk.startswith(qu):
            score = max(score, 82.0)
        elif ql in tk.lower():
            score = max(score, 72.0)

        if name_l == ql:
            score = max(score, 92.0)
        elif ql in name_l:
            score = max(score, 74.0)
        elif ql in cat_l or ql in sub_l:
            score = max(score, 62.0)

        if score <= 0.0:
            ratio = difflib.SequenceMatcher(None, qu, tk).ratio()
            if ratio >= 0.60:
                score = round(ratio * 45.0, 2)

        if score > 0.0:
            scored.append({
                "ticker": tk,
                "name": name,
                "cat": cat,
                "score": score,
            })

    scored.sort(key=lambda x: (-float(x["score"]), x["ticker"]))
    return scored[:max_n]


def resolve_ticker(query: str, snapshot: Optional[Dict[str, Any]]) -> Optional[str]:
    """
    精确/高置信度解析用户输入至单个监控池代码；无法高置信确认时返回 None（触发优雅提示与建议）。
    """
    if not isinstance(snapshot, dict):
        return None
    tickers_map = _combined_snapshot_items(snapshot)
    if not tickers_map:
        return None

    raw_q = str(query or "").strip()
    if not raw_q:
        return None
    ql = raw_q.lower()
    qu = raw_q.upper()

    if qu in tickers_map:
        return qu

    if ql in BUILTIN_TICKER_ALIASES:
        for sym in BUILTIN_TICKER_ALIASES[ql]:
            if sym.upper() in tickers_map:
                return sym.upper()

    # 若支持 Autocomplete 选择标签回传（如 "NVDA · NVIDIA (芯片算力)"）也兼容提取前缀代码
    if " · " in raw_q:
        prefix = raw_q.split(" · ", 1)[0].strip().upper()
        if prefix in tickers_map:
            return prefix

    # 精确中文名称匹配
    for tk_raw, item in tickers_map.items():
        if isinstance(item, dict) and str(item.get("name") or "").strip().lower() == ql:
            return str(tk_raw).upper()

    # 唯一前缀或唯一名称子串匹配
    prefix_hits = [str(tk).upper() for tk in tickers_map.keys() if str(tk).upper().startswith(qu)]
    if len(prefix_hits) == 1:
        return prefix_hits[0]

    sub_hits = [
        str(tk).upper()
        for tk, item in tickers_map.items()
        if isinstance(item, dict) and ql in str(item.get("name") or "").lower()
    ]
    if len(sub_hits) == 1:
        return sub_hits[0]

    return None


def build_autocomplete_choices(
    query: str,
    snapshot: Optional[Dict[str, Any]],
    limit: int = 25,
) -> List[Tuple[str, str]]:
    """构建符合 Discord 100 字符上限与 25 条数量上限的 Autocomplete `(展示名, value)` 列表。"""
    cands = search_ticker_candidates(query, snapshot, limit=limit)
    choices: List[Tuple[str, str]] = []
    for c in cands[:25]:
        tk = str(c["ticker"])
        name = str(c.get("name") or tk)
        cat = str(c.get("cat") or "")
        label = f"{tk} · {name}" + (f" ({cat})" if cat else "")
        if len(label) > 100:
            label = label[:97] + "..."
        choices.append((label, tk[:100]))
    return choices


def _rel_pct_str(level_px: Any, spot_px: Any) -> str:
    lv = _opt_float(level_px)
    sp = _opt_float(spot_px)
    if lv is None or sp is None or lv <= 0 or sp <= 0:
        return ""
    diff = ((lv - sp) / sp) * 100.0
    return f" ({diff:+.1f}%)"


def _plain_regime_label(snapshot: Optional[Dict[str, Any]]) -> str:
    snap = snapshot if isinstance(snapshot, dict) else {}
    code = str(snap.get("market_regime") or "").strip().upper()
    if code == "BEAR_DEFENSE":
        return "空头防守（大盘偏弱，管住手）"
    if code == "BULL_TREND":
        return "多头顺风（大盘偏强）"
    if code == "NEUTRAL_CHOP":
        return "震荡分化（挑强做、别追高）"
    cn = str(snap.get("market_regime_cn") or "").strip()
    return cn.replace("🔴 ", "").replace("🟢 ", "").replace("🟡 ", "") or "稳健观察"


def _pick_profit_protection_line(item: Dict[str, Any], price: Optional[float]) -> Optional[float]:
    """为止盈/高位震荡标的选择合理的利润保护线（优先均线/防守止损/破前压力转支撑）。"""
    ref_spot = price if (price and price > 0) else _opt_float(item.get("last"))
    cands: List[float] = []
    sr_state = str(item.get("sr_breach_state") or "").upper()
    anc_r1 = _opt_float(item.get("anchor_r1") if item.get("anchor_r1") is not None else item.get("r1"))
    anc_r2 = _opt_float(item.get("anchor_r2") if item.get("anchor_r2") is not None else item.get("r2"))
    anc_s1 = _opt_float(item.get("anchor_s1") if item.get("anchor_s1") is not None else item.get("s1"))
    for raw in (
        item.get("ema20"),
        item.get("entry_stop_loss"),
        anc_r2 if sr_state == "ALL_RESISTANCE_BROKEN" else None,
        anc_r1 if sr_state == "R1_BROKEN" else None,
        item.get("vwap"),
        anc_s1,
    ):
        fv = _opt_float(raw)
        if fv is not None and fv > 0:
            if ref_spot and ref_spot > 0:
                if fv < ref_spot * 0.995:
                    cands.append(fv)
            else:
                cands.append(fv)
    if cands:
        return round(max(cands), 2)
    for raw in (item.get("entry_stop_loss"), item.get("vwap"), anc_s1):
        fv = _opt_float(raw)
        if fv is not None and fv > 0:
            return round(fv, 2)
    return None


def build_check_embed_dict(
    query: str,
    snapshot: Optional[Dict[str, Any]],
    live_quotes: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建 `/check <ticker>` 3 秒通俗诊断卡 Embed 字典。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()

    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("tickers"), dict) or not snapshot["tickers"]:
        return {
            "title": "⏳ 量化雷达数据还没准备好",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：主雷达正在刷新最新行情，稍等一两分钟再查。\n"
                "本地只读快照 `data_cache/latest_radar_snapshot.json` 暂未生成或为空，请稍后重试。"
            ),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    tickers_map = _combined_snapshot_items(snapshot)
    tk = resolve_ticker(query, snapshot)
    if not tk or tk not in tickers_map:
        cands = search_ticker_candidates(query, snapshot, limit=5)
        sug_lines = [
            f"• **{c['ticker']}** · {c['name']}" + (f"（{c['cat']}）" if c.get("cat") else "")
            for c in cands
        ]
        sug_block = "\n".join(sug_lines) if sug_lines else "• 热门示例：`NVDA` · `SOXL` · `KSTR` · `512690` · `科创50` · `恒生科技`"
        return {
            "title": f"🔍 没找到「{str(query or '').strip()[:40] or '--'}」",
            "description": _strip_bare_hr_lines(
                f"💬 一句话结论：这只票不在当前监控名单里（支持美股 81 只 + 亚太/A股 16 只，支持大小写和中文搜名字）。\n\n"
                f"**您是不是要找：**\n{sug_block}"
            ),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    item = tickers_map[tk]

    # V5.6 亚太纯指数 (6 只 · pt 零 $) 与 A 股场内 ETF (10 只 · ¥ 三位小数零 $) 专属只读诊断卡
    item_kind = str(item.get("kind") or "").upper()
    if item_kind in ("APAC_INDEX", "ASHARE_ETF") or (
        isinstance(snapshot.get("apac_ashare_items"), dict) and tk in snapshot["apac_ashare_items"]
    ):
        p_unit = str(item.get("price_unit") or ("cny" if item_kind == "ASHARE_ETF" else "pts")).lower()
        is_cny = (p_unit == "cny")
        fp = lambda v: _fmt_price(v, is_pts=(not is_cny), price_unit=p_unit)
        px_v = _opt_float(item.get("last") or item.get("price"))
        pct_v = _opt_float(item.get("pct_change"))
        rsi_v = _opt_float(item.get("rsi"))
        ma20_v = _opt_float(item.get("ma20"))
        ma50_v = _opt_float(item.get("ma50"))
        bias20_v = _opt_float(item.get("bias_ma20"))
        if bias20_v is None and px_v is not None and ma20_v is not None and ma20_v > 0:
            bias20_v = round(((px_v - ma20_v) / ma20_v) * 100.0, 2)
        s1_v, s2_v = _opt_float(item.get("s1")), _opt_float(item.get("s2"))
        r1_v, r2_v = _opt_float(item.get("r1")), _opt_float(item.get("r2"))
        turn_v = _opt_float(item.get("turnover"))
        sess_lbl = str(item.get("session_label") or ("A股交易时段 09:30–15:00 CST" if is_cny else "亚太交易时段"))
        name_a = str(item.get("name") or tk)
        cat_a = str(item.get("cat") or ("A股ETF" if is_cny else "亚太指数"))
        sub_a = str(item.get("sub") or "")
        unit_suffix = "" if is_cny else " pt"

        if pct_v is not None and pct_v >= 1.2 and (bias20_v is None or bias20_v >= 0):
            icon_a, clr_a, verdict_a = "🟢", 0x10B981, "走势偏强，站稳短期均线，留意回踩支撑承接、别情绪追高。"
        elif pct_v is not None and pct_v <= -1.5:
            icon_a, clr_a, verdict_a = "🔴", 0xEF4444, "短线回调承压，重点观察下方支撑位是否止跌企稳，暂不急于左侧接刀。"
        else:
            icon_a, clr_a, verdict_a = "🟡", 0xF59E0B, "震荡整理格局，围绕均线与撑压区间高抛低吸或耐心观望。"

        turn_str = "--"
        if turn_v is not None and turn_v > 0:
            if turn_v >= 1e8:
                turn_str = f"{turn_v / 1e8:.2f} 亿元" if is_cny else f"{turn_v / 1e8:.2f} 亿"
            elif turn_v >= 1e4:
                turn_str = f"{turn_v / 1e4:.1f} 万元" if is_cny else f"{turn_v / 1e4:.1f} 万"
            else:
                turn_str = f"{turn_v:,.0f}"

        px_line = f"{'现价' if is_cny else '点位'} **{fp(px_v)}{unit_suffix}**（今日 **{_fmt_pct(pct_v)}**）\n🕒 {sess_lbl}"
        if turn_str != "--":
            px_line += f" ｜ 成交额：{turn_str}"
        sr_lines = [
            f"• 下方支撑：**{fp(s1_v)}{unit_suffix}**{_rel_pct_str(s1_v, px_v)} ｜ 深度支撑 {fp(s2_v)}{unit_suffix}{_rel_pct_str(s2_v, px_v)}",
            f"• 上方压力：**{fp(r1_v)}{unit_suffix}**{_rel_pct_str(r1_v, px_v)} ｜ 强压力 {fp(r2_v)}{unit_suffix}{_rel_pct_str(r2_v, px_v)}",
        ]
        if rsi_v is None:
            rsi_lbl = "数据不足"
        elif rsi_v < 30.0:
            rsi_lbl = "超卖留意企稳"
        elif rsi_v < 40.0:
            rsi_lbl = "偏弱/临近超卖"
        elif rsi_v <= 60.0:
            rsi_lbl = "中性区间"
        elif rsi_v <= 70.0:
            rsi_lbl = "偏强留意动能"
        else:
            rsi_lbl = "超买防回落"
        bias20_txt = f"{bias20_v:+.2f}%" if bias20_v is not None else "--"
        ema20_v = _opt_float(item.get("ema20")) or ma20_v
        poc_v = _opt_float(item.get("poc"))
        rs20_v = _opt_float(item.get("rs_20d"))
        vwap_v = _opt_float(item.get("vwap"))
        vwap_diff_v = _opt_float(item.get("vwap_diff_pct"))
        sl_short_v = _opt_float(item.get("entry_stop_loss"))
        ai_l = _opt_float(item.get("ai_long_win_rate_pct"))
        ai_s = _opt_float(item.get("ai_short_win_rate_pct"))
        ai_dir = _opt_float(item.get("ai_direction_score"))
        ai_sig = str(item.get("ai_signal_cn") or "").strip()
        ai_badge = str(item.get("ai_sample_badge") or "").strip()
        ai_us_dt = str(item.get("ai_us_lead_date") or "").strip()

        if sl_short_v is not None and sl_short_v > 0:
            sr_lines.append(f"• 短线防守止损：**{fp(sl_short_v)}{unit_suffix}**{_rel_pct_str(sl_short_v, px_v)}" + (f" ｜ 成交密集区 POC：{fp(poc_v)}{unit_suffix}" if (poc_v and poc_v > 0) else ""))
        elif poc_v is not None and poc_v > 0:
            sr_lines.append(f"• 成交密集区 POC：**{fp(poc_v)}{unit_suffix}**{_rel_pct_str(poc_v, px_v)}")

        tech_lines = [
            f"• **均线锚点**：EMA20 {fp(ema20_v)}{unit_suffix}（MA20 偏离 {bias20_txt}）｜ MA50 {fp(ma50_v)}{unit_suffix}",
            f"• **14日 RSI**：{_fmt_num(rsi_v, 1)}（{rsi_lbl}）" + (f" ｜ **20日超额RS**：{rs20_v:+.1f}%" if rs20_v is not None else ""),
        ]
        if vwap_v is not None and vwap_v > 0:
            vd_s = f"（{vwap_diff_v:+.2f}%）" if vwap_diff_v is not None else ""
            tech_lines.append(f"• **日内 VWAP**：{fp(vwap_v)}{unit_suffix}{vd_s}")
        tech_lines.append("• **分区**：🇨🇳 亚太/A股只读行情（免费源 · 独立隔离）")

        fields_a = [
            {"name": "💴 实时行情" if is_cny else "📊 指数点位", "value": px_line[:1024], "inline": False},
        ]
        if ai_l is not None and ai_s is not None:
            badge_s = f" · `{ai_badge}`" if ai_badge else ""
            us_s = f" ｜ T-1外盘锚点：{ai_us_dt}" if ai_us_dt else ""
            dir_s = f"{ai_dir:+.1f}" if ai_dir is not None else "--"
            ai_val = (
                f"5日多头胜率 **{ai_l:.1f}%** vs 空头 **{ai_s:.1f}%**（方向分 `{dir_s}`{badge_s}）\n"
                f"• 独立模型结论：**{ai_sig or '中性整理'}**{us_s}"
            )
            fields_a.append({"name": "🤖 亚太独立 AI 胜率", "value": ai_val[:1024], "inline": False})
        fields_a.extend([
            {"name": "🧱 关键撑压" if is_cny else "🧱 关键点位", "value": "\n".join(sr_lines)[:1024], "inline": False},
            {"name": "📐 技术体检", "value": "\n".join(tech_lines)[:1024], "inline": False},
        ])

        apac_meta = snapshot.get("apac_ashare_meta") if isinstance(snapshot.get("apac_ashare_meta"), dict) else {}
        upd_cst_raw = str(apac_meta.get("updated_at_cst") or "").strip()
        upd_cst_clean = upd_cst_raw[:-3].strip() if upd_cst_raw.upper().endswith("CST") else upd_cst_raw
        apac_footer = (
            f"亚太/A股快照更新: {upd_cst_clean} CST · 仅作量化参考"
            if upd_cst_clean
            else footer_txt
        )
        return {
            "title": f"{icon_a} {tk} · {name_a}（{cat_a}）"[:256],
            "description": _strip_bare_hr_lines(
                f"💬 一句话结论：**{verdict_a}**" + (f"\n定位：{sub_a}" if sub_a else "")
            ),
            "color": clr_a,
            "fields": fields_a,
            "timestamp": now_iso,
            "footer": {"text": apac_footer},
        }
    stance = str(item.get("decision_stance") or "NEUTRAL").upper()
    verdict = str(item.get("decision_verdict") or "")
    is_inv = bool(item.get("is_inverse_hedge") or tk in ("SQQQ", "SOXS", "VIXY"))
    is_ipo = bool(item.get("is_ipo"))
    is_crash = bool(item.get("is_crash_halt")) or ("暴跌风险" in verdict)
    is_cooling = bool(item.get("is_cooling_halt")) or ("大跌冷却" in verdict)
    is_broken_bear = bool(item.get("is_broken_bearish")) or ("空头占优" in verdict)
    is_stop = bool(item.get("is_stop")) or ("跌破支撑" in verdict)
    is_pit = bool(item.get("is_pit")) or ("低吸窗口" in verdict)
    is_pit_watch = bool(item.get("is_pit_watch")) or ("先观望" in verdict)
    is_deep_pb = bool(item.get("is_deep_pullback")) or ("深度回调" in verdict)
    is_broken_reb = bool(item.get("is_broken_rebound")) or ("短线反抽" in verdict)
    is_tp_mode = bool(item.get("is_take_profit")) or any(k in verdict for k in ("止盈", "高位震荡", "落袋"))
    is_bear = bool(item.get("is_bear_defense_card")) or (stance == "BEAR") or is_crash or is_cooling or is_broken_bear or is_stop

    if is_bear:
        color = 0xEF4444
        stance_icon = "🔴"
    elif stance == "BULL" and not is_tp_mode and not is_inv and not is_ipo:
        color = 0x10B981
        stance_icon = "🟢"
    else:
        color = 0xF59E0B
        stance_icon = "🟡"

    name = str(item.get("name") or tk)
    cat = str(item.get("cat") or "核心池")
    is_pts_tk = bool(tk == "KOSPI" or item.get("price_unit") == "pts" or item.get("is_index"))
    price = _opt_float(item.get("price") or item.get("last"))
    last = _opt_float(item.get("last"))
    eff_pct = _opt_float(item.get("effective_pct") if item.get("effective_pct") is not None else item.get("pct_change"))
    pct_rth = _opt_float(item.get("pct_change"))
    ext_px = _opt_float(item.get("ext_price"))
    ext_pct = _opt_float(item.get("ext_pct"))
    sess_code = str(snapshot.get("session_code") or "").strip().upper()
    if not sess_code and isinstance(live_quotes, dict):
        sess_code = str(live_quotes.get("session") or "").strip().upper()
    sess_tag = str(item.get("session_tag") or "").strip()

    is_post_or_weekend = sess_code in (
        "POST_MARKET", "AFTER_HOURS", "WEEKEND", "WEEKEND_CLOSED", "HOLIDAY", "MAINTENANCE_PAUSE",
    ) or (not sess_code and sess_tag in ("休市", "盘后"))
    is_pre_or_night = sess_code in ("PRE_MARKET", "OVERNIGHT", "OVERNIGHT_23X5") or (
        not sess_code and sess_tag in ("盘前", "夜盘")
    )

    if isinstance(live_quotes, dict) and not is_pts_tk:
        lq_map = live_quotes.get("q") or live_quotes.get("quotes") or {}
        lq_it = lq_map.get(tk) if isinstance(lq_map, dict) else None
        if isinstance(lq_it, dict):
            lq_p = _opt_float(lq_it.get("p"))
            lq_c = _opt_float(lq_it.get("c"))
            lq_ep = _opt_float(lq_it.get("ep"))
            lq_ec = _opt_float(lq_it.get("ec"))
            if is_pre_or_night or is_post_or_weekend:
                rth_ref = last or price
                if lq_ep is not None and lq_ep > 0:
                    ext_px = lq_ep
                    if lq_ec is not None:
                        ext_pct = lq_ec
                    elif rth_ref and rth_ref > 0:
                        ext_pct = round(((lq_ep - rth_ref) / rth_ref) * 100.0, 2)
                elif (
                    lq_p is not None
                    and lq_p > 0
                    and rth_ref
                    and rth_ref > 0
                    and abs(lq_p - rth_ref) > 1e-6
                    and sess_code in ("OVERNIGHT", "OVERNIGHT_23X5", "PRE_MARKET", "POST_MARKET", "AFTER_HOURS")
                ):
                    # 兼容旧格式 live_quotes（若未拆分 ep/ec，p 即为盘外最新价）
                    ext_px = lq_p
                    ext_pct = round(((lq_p - rth_ref) / rth_ref) * 100.0, 2)
            else:
                if lq_p is not None and lq_p > 0:
                    price = lq_p
                    if lq_c is not None:
                        pct_rth = lq_c
                        eff_pct = lq_c

    anc_s1 = item.get("anchor_s1") if item.get("anchor_s1") is not None else item.get("s1")
    anc_s2 = item.get("anchor_s2") if item.get("anchor_s2") is not None else item.get("s2")
    anc_r1 = item.get("anchor_r1") if item.get("anchor_r1") is not None else item.get("r1")
    anc_r2 = item.get("anchor_r2") if item.get("anchor_r2") is not None else item.get("r2")
    s1_src = item.get("s1_source")
    s2_src = item.get("s2_source")
    r1_src = item.get("r1_source")
    r2_src = item.get("r2_source")
    sr_state = str(item.get("sr_breach_state") or "INTACT").upper()

    # 预先计算均价线有效性与大盘/AI 阻挡原因，保证「一句话结论 / 怎么操作 / 通俗体检」100% 自洽不打架
    vwap_val = _opt_float(item.get("vwap"))
    vwap_diff = _opt_float(item.get("vwap_diff_pct"))
    vwap_stale = bool(item.get("vwap_stale")) or (sess_code not in ("", "REGULAR"))
    has_live_vwap = bool((not vwap_stale) and vwap_val and vwap_val > 0)
    above_live_vwap = bool(has_live_vwap and price is not None and price > 0 and price >= vwap_val)
    vr_snap = snapshot.get("vix_regime") if isinstance(snapshot.get("vix_regime"), dict) else {}
    l_wr = _opt_float(item.get("ai_long_win_rate_pct"))
    s_wr = _opt_float(item.get("ai_short_win_rate_pct"))
    l_raw = _opt_float(item.get("ai_long_raw_pct"))
    is_bear_env = (str(snapshot.get("market_regime") or "").upper() == "BEAR_DEFENSE") or bool(vr_snap.get("vix_hard_brake"))

    block_reasons: List[str] = []
    if is_bear_env and not is_inv:
        block_reasons.append("大盘空头防守" if not vr_snap.get("vix_hard_brake") else "大盘空头防守且恐慌倒挂")
    if l_wr is not None and l_wr < 55.0:
        block_reasons.append("AI 胜率不足")
    block_reason_txt = "、".join(block_reasons) if block_reasons else "尚未走出高胜率右侧买点"

    # 薄盘夜盘/盘前/盘后判定（严禁把薄盘报价误判为有效突破/有效击穿）
    is_thin_ext = (not is_pts_tk) and (
        sess_code in ("OVERNIGHT", "OVERNIGHT_23X5", "PRE_MARKET", "POST_MARKET", "AFTER_HOURS")
        or (not sess_code and sess_tag in ("夜盘", "盘前", "盘后"))
    )
    thin_sess_cn = (
        "夜盘"
        if (sess_code in ("OVERNIGHT", "OVERNIGHT_23X5") or sess_tag == "夜盘")
        else ("盘前" if (sess_code == "PRE_MARKET" or sess_tag == "盘前") else "盘后")
    )

    if is_ipo:
        one_liner = "刚上市没几天，波动大、规律还没出来，先看少动。"
    elif is_crash:
        one_liner = "正在暴跌，千万别手痒抄底，先看戏等企稳。"
    elif is_cooling:
        one_liner = "刚经历急跌，余震还没消，暂时别急着抄底。"
    elif is_bear:
        if vwap_stale:
            one_liner = "趋势走弱还没止跌，千万别手痒抄底，等正规盘开盘确认企稳再看。"
        elif above_live_vwap:
            one_liner = f"趋势仍偏弱，现价虽在均价线上方但受{block_reason_txt}压制，千万别手痒抄底。"
        else:
            one_liner = "趋势走弱还没止跌，千万别手痒抄底，等重新站稳均价线再看。"
    elif is_tp_mode:
        one_liner = "涨太高了别追，手里有货的记得分批落袋保护利润。"
    elif is_inv:
        one_liner = "这是大盘下跌时的反向防守工具，只适合短线对冲，涨多了别追、别长拿。"
    elif is_pit_watch:
        one_liner = "快到低吸位置了，但板块或大盘还偏弱，先忍住别急着接刀。"
    elif is_deep_pb:
        if vwap_stale:
            one_liner = "回撤比较深且当前为非正规盘，等正规盘开盘确认止跌与新均价线承接再考虑。"
        elif above_live_vwap:
            one_liner = f"回撤较深，现价虽在均价线上方，但{block_reason_txt}，暂不追高、先观望。"
        else:
            one_liner = "回撤比较深但还没完全止跌，等股价放量站回均价线上方再考虑。"
    elif is_broken_reb:
        one_liner = "大趋势还偏弱，现在只是跌多了反抽一下，快进快出别贪心。"
    elif stance == "BULL":
        if sr_state == "ALL_RESISTANCE_BROKEN" and not is_thin_ext:
            one_liner = "走势非常强，已冲破今天所有原定压力，拿稳筹码跟着均价线移动止盈、别追高。"
        elif is_pit:
            one_liner = "跌到了关键支撑区且开始止跌，可留意低吸机会并带好止损。"
        else:
            one_liner = "走势偏强且站稳节奏，可留意回踩均价线或支撑位时的机会，别忘了设止损。"
    else:
        one_liner = "正在不上不下地晃悠，没有高把握买点，先观望最省心。"

    # 1. 💰 价格（严格区分盘后/休市薄盘 vs 正规盘收盘；KOSPI 显示韩国 KRX 时段与无$点数）
    if is_pts_tk:
        krx_lbl = str(item.get("krx_session_label") or "韩国交易时段 09:00–15:30 KST").strip()
        price_text = f"指数点位 **{_fmt_price(last or price, is_pts=True)} pt**（{_fmt_pct(pct_rth if pct_rth is not None else eff_pct)} · {krx_lbl}）"
    elif is_post_or_weekend:
        if ext_px and ext_px > 0 and last and last > 0:
            price_text = f"盘后 **{_fmt_price(ext_px)}**（盘后 {_fmt_pct(ext_pct)}，休市薄盘别当真）｜正规盘收 **{_fmt_price(last)}**（{_fmt_pct(pct_rth)}）"
        else:
            price_text = f"正规盘收 **{_fmt_price(last or price)}**（{_fmt_pct(pct_rth if pct_rth is not None else eff_pct)}）· 当前休市"
    elif is_pre_or_night:
        ext_lbl = "夜盘" if (sess_code in ("OVERNIGHT", "OVERNIGHT_23X5") or sess_tag == "夜盘") else "盘前"
        if ext_px and ext_px > 0 and last and last > 0:
            price_text = f"{ext_lbl} **{_fmt_price(ext_px)}**（{ext_lbl} {_fmt_pct(ext_pct)}，薄盘供参考）｜上日正规盘收 **{_fmt_price(last)}**（{_fmt_pct(pct_rth)}）"
        else:
            price_text = f"上日正规盘收 **{_fmt_price(last or price)}**（{_fmt_pct(pct_rth if pct_rth is not None else eff_pct)}）· {ext_lbl}暂无新成交"
    else:
        price_text = f"现价 **{_fmt_price(price)}**（今日 {_fmt_pct(pct_rth if pct_rth is not None else eff_pct)} · 常规盘中）"

    # 2. 🎯 怎么操作（非正规盘禁用旧 VWAP 当入场条件；正规盘严格校验价格与实时 VWAP 位置防自相矛盾）
    res_badge = str(item.get("resonance_badge_text") or item.get("four_h_div") or "").strip()
    res_suppressed = bool(item.get("resonance_suppressed"))
    opt_lim = item.get("optimal_limit")
    sl_px = item.get("entry_stop_loss")
    tp_px = item.get("target_profit_price")

    op_lines: List[str] = []
    if is_bear:
        op_lines.append("🚫 **别抄底 · 先管住手等右边走稳**")
        if vwap_stale:
            op_lines.append("当前为非正规盘（昨日均价线仅供参考），等待正规盘开盘确认止跌、新均价线承接与放量转强再考虑。")
        elif above_live_vwap:
            op_lines.append(f"现价虽在均价线 {_fmt_price(vwap_val)} 上方，但受{block_reason_txt}压制，暂不追高、耐心等趋势转强。")
        else:
            vwap_cond = f"放量站稳均价线 {_fmt_price(vwap_val)}" if has_live_vwap else "放量止跌转强"
            if sr_state == "ALL_SUPPORT_BREACHED" and anc_s2:
                op_lines.append(f"观察条件：至少等放量收回原支撑 {_fmt_price(anc_s2)} 或{vwap_cond}，别在下跌半途接刀。")
            else:
                op_lines.append(f"观察条件：至少等{vwap_cond}、不再创新低，确认止跌了再考虑。")
        if res_suppressed and res_badge:
            badge_disp = res_badge if res_badge.startswith("⚠️") else f"⚠️ {res_badge}"
            op_lines.append(f"{badge_disp}（别把弱势超跌误当成见底买点）")
    elif is_tp_mode:
        op_lines.append("🟣 **别追高 · 手里有货的分批止盈**")
        prot_px = _pick_profit_protection_line(item, price)
        if prot_px:
            op_lines.append(f"🛡️ **利润保护线**：**{_fmt_price(prot_px)}**{_rel_pct_str(prot_px, price)}（跌破这里说明冲高结束，先落袋保护利润）")
        elif has_live_vwap:
            op_lines.append(f"🛡️ **利润保护线**：盯紧当日均价线 {_fmt_price(vwap_val)}，跌破及时落袋。")
        else:
            op_lines.append("🛡️ **利润保护线**：当前为非正规盘，等正规盘开盘盯紧新均价线，走弱及时落袋。")
        if is_inv:
            op_lines.append("⚠️ 反向杠杆损耗大、波动剧烈，见好就收别恋战；空仓现在绝对别追。")
        else:
            op_lines.append("💡 没上车的别追涨，等充分回踩企稳再说。")
    elif is_inv:
        op_lines.append("🛡️ **反向防守工具 · 别追高，仅限大盘大跌时短线对冲**")
        prot_px = _pick_profit_protection_line(item, price)
        if prot_px:
            op_lines.append(f"🛡️ **利润保护线**：**{_fmt_price(prot_px)}**{_rel_pct_str(prot_px, price)}（走弱及时兑现，不长期拿着耗损净值）")
    elif stance != "BULL":
        op_lines.append("👀 **先观望 · 暂不急着买入**")
        if vwap_stale:
            if is_broken_reb and anc_r1:
                op_lines.append(f"当前为非正规盘（昨日均价线仅供参考），反抽接近原压力 {_fmt_price(anc_r1)} 附近容易遇阻，等待正规盘开盘确认新均价线与高胜率信号再动手。")
            else:
                op_lines.append("当前为非正规盘（昨日均价线仅供参考），等待正规盘开盘确认新均价线与高胜率信号再动手。")
        elif above_live_vwap:
            op_lines.append(f"现价虽在均价线 {_fmt_price(vwap_val)} 上方，但{block_reason_txt}，暂不追高、继续观望。")
        else:
            vwap_cond = f"站稳均价线 {_fmt_price(vwap_val)}" if has_live_vwap else "走出明确强势"
            if is_broken_reb and anc_r1:
                op_lines.append(f"短线反抽到原压力 {_fmt_price(anc_r1)} 附近容易遇阻，{vwap_cond}前小仓短做或继续看戏。")
            else:
                op_lines.append(f"等待股价{vwap_cond}并走出高胜率多头信号再动手。")
    else:
        if (_opt_float(opt_lim) or 0) > 0:
            op_lines.append(f"🟢 **参考关注价**：**{_fmt_price(opt_lim)}**{_rel_pct_str(opt_lim, price)}（回踩这附近企稳再考虑）")
        elif has_live_vwap:
            op_lines.append(f"🟢 **顺势低吸**：不追高，留意回踩均价线 {_fmt_price(vwap_val)} 附近企稳机会")
        else:
            op_lines.append("🟢 **顺势低吸**：不追高，等正规盘开盘回踩新均价线附近企稳机会")
        if (_opt_float(sl_px) or 0) > 0:
            op_lines.append(f"🛡️ **防守止损线**：**{_fmt_price(sl_px)}**{_rel_pct_str(sl_px, price)}（跌破先撤退保本金）")
        tp_use = tp_px if (_opt_float(tp_px) or 0) > 0 else anc_r1
        if (_opt_float(tp_use) or 0) > 0:
            op_lines.append(f"🏁 **上方目标参考**：**{_fmt_price(tp_use)}**{_rel_pct_str(tp_use, price)}")
        if sr_state == "ALL_RESISTANCE_BROKEN" and not is_thin_ext:
            op_lines.append("🚀 今日原定压力已全破，不猜天花板，沿均价线移动止盈。")

    # 3. 🧱 关键价位（薄盘夜盘/盘前/盘后严禁误判“已突破转支撑 / 已击穿转压”，统一降级为待正规盘确认）
    def _src_plain(src_val: Any) -> str:
        su = str(src_val or "").upper()
        if su == "ATR_ESTIMATE":
            return "（估算参考，无真实筹码）"
        if su == "GAP_PULLBACK":
            return "（缺口回撤）"
        return ""

    if sr_state == "ALL_SUPPORT_BREACHED":
        if is_thin_ext:
            levels_lines = [
                f"🌙 **{thin_sess_cn}暂破原定支撑带（原支撑一 {_fmt_price(anc_s1)} / 原支撑二 {_fmt_price(anc_s2)}）**（薄盘不计有效破位，待正规盘开盘确认）",
                f"薄盘波动放大，不急于左侧接刀；上方原压力参考 {_fmt_price(anc_r1)}{_src_plain(r1_src)}",
            ]
        else:
            levels_lines = [
                f"⚠️ **今日原定支撑已全线跌穿**（原支撑一 {_fmt_price(anc_s1)} / 原支撑二 {_fmt_price(anc_s2)}），**下方无真实支撑，别猜底**",
                f"上方先看压力：原支撑二 **{_fmt_price(anc_s2)}**{_src_plain(s2_src)} ➔ 原压力一 **{_fmt_price(anc_r1)}**{_src_plain(r1_src)}",
            ]
    elif sr_state == "S1_BREACHED":
        if is_thin_ext:
            levels_lines = [
                f"🌙 **{thin_sess_cn}暂破原支撑 {_fmt_price(anc_s1)}（薄盘不计有效破位，待正规盘开盘确认）**",
                f"下方退守观察：**{_fmt_price(anc_s2)}**{_src_plain(s2_src)}{_rel_pct_str(anc_s2, price)} ｜ 上方原压力：{_fmt_price(anc_r1)}{_src_plain(r1_src)}",
            ]
        else:
            levels_lines = [
                f"📉 原支撑一 {_fmt_price(anc_s1)} 已跌穿（转为上方压力），半空别接刀",
                f"下方退守支撑二：**{_fmt_price(anc_s2)}**{_src_plain(s2_src)}{_rel_pct_str(anc_s2, price)} ｜ 上方压力：{_fmt_price(anc_s1)} / {_fmt_price(anc_r1)}{_src_plain(r1_src)}",
            ]
    elif sr_state == "ALL_RESISTANCE_BROKEN":
        if is_thin_ext:
            levels_lines = [
                f"🌙 **{thin_sess_cn}暂越原阻力 {_fmt_price(anc_r1)} / {_fmt_price(anc_r2)}（薄盘不计有效突破，待正规盘放量站稳确认）**",
                f"薄盘易出现虚拉回落，暂不判定为防守底线，等待正规盘真成交确认",
            ]
        else:
            levels_lines = [
                f"🚀 **已突破今日全部原定阻力**（原压力一 {_fmt_price(anc_r1)} / 原压力二 {_fmt_price(anc_r2)}），上方不硬猜天花板",
                f"原压力二 **{_fmt_price(anc_r2)}** 现转为防守底线{_rel_pct_str(anc_r2, price)}，跌不破可继续拿着跟趋势",
            ]
    elif sr_state == "R1_BROKEN":
        if is_thin_ext:
            levels_lines = [
                f"🌙 **{thin_sess_cn}暂越原阻力 {_fmt_price(anc_r1)}（薄盘不计有效突破，待正规盘放量站稳确认）**{_rel_pct_str(anc_r1, price)}，上方近端观察 **{_fmt_price(anc_r2)}**{_src_plain(r2_src)}{_rel_pct_str(anc_r2, price)}",
                f"薄盘流动性偏浅，不追虚拉冲高，等正规盘开盘放量站稳 {_fmt_price(anc_r1)} 再确认",
            ]
        else:
            levels_lines = [
                f"📈 **已突破原阻力 {_fmt_price(anc_r1)}（现转为支撑）**{_rel_pct_str(anc_r1, price)}，上看 **{_fmt_price(anc_r2)}**{_src_plain(r2_src)}{_rel_pct_str(anc_r2, price)}",
                f"不追冲高针，等回踩原阻力 {_fmt_price(anc_r1)} 或均价线站稳更稳妥",
            ]
    else:
        sup_s = f"下方支撑：**{_fmt_price(anc_s1)}**{_src_plain(s1_src)}{_rel_pct_str(anc_s1, price)}"
        if anc_s2:
            sup_s += f" / 深度支撑 {_fmt_price(anc_s2)}{_src_plain(s2_src)}"
        res_s = f"上方压力：**{_fmt_price(anc_r1)}**{_src_plain(r1_src)}{_rel_pct_str(anc_r1, price)}"
        if anc_r2:
            res_s += f" / 强压力 {_fmt_price(anc_r2)}{_src_plain(r2_src)}"
        levels_lines = [sup_s, res_s]

    # 4. 📊 通俗体检（把所有技术指标翻成 4 句大白话）
    if vwap_val and vwap_val > 0 and price:
        diff_v = vwap_diff if vwap_diff is not None else (((price - vwap_val) / vwap_val) * 100.0)
        pos_w = "上方" if diff_v >= 0 else "下方"
        mood_w = "偏强（买盘占优）" if diff_v >= 0.3 else ("偏弱（上方有抛压）" if diff_v <= -0.3 else "贴近均价（多空胶着）")
        stale_w = "（昨日参考）" if vwap_stale else ""
        vwap_line = f"• **均价线**：现价在均价线 {_fmt_price(vwap_val)} {pos_w}（{diff_v:+.1f}%），{mood_w}{stale_w}"
    else:
        vwap_line = "• **均价线**：暂无当日均价数据"

    cor = item.get("corridor") if isinstance(item.get("corridor"), dict) else {}
    cor_stat = str(cor.get("status") or "").upper()
    is_non_rth_prior_band = sess_code in (
        "OVERNIGHT", "OVERNIGHT_23X5", "POST_MARKET", "AFTER_HOURS",
        "WEEKEND", "WEEKEND_CLOSED", "HOLIDAY", "MAINTENANCE_PAUSE",
    )
    if cor_stat == "BELOW_P25":
        path_desc = "比预期弱很多，已跌破正常波动范围"
    elif cor_stat == "ABOVE_P75":
        if is_non_rth_prior_band and (is_crash or is_bear):
            path_desc = "尾盘回升至上日模型上沿上方（仍处空头防守，仅作参考）"
        else:
            path_desc = "走势很强，超出正常预期"
    elif cor_stat == "IN_CORRIDOR":
        path_desc = "基本按正常预期节奏走，没明显走坏"
    else:
        path_desc = "今日正常波动范围尚未生成"
    pm_hl = ""
    if cor.get("pmh") or cor.get("pml"):
        pm_prefix = "上日盘前" if is_non_rth_prior_band else "盘前"
        pm_hl = f"（{pm_prefix}高 {_fmt_price(cor.get('pmh'))} / {pm_prefix}低 {_fmt_price(cor.get('pml'))}）"
    if is_non_rth_prior_band:
        path_line = f"• **上日波动带**：{path_desc}{pm_hl}（上日参考 · 开盘重置）"
    else:
        path_line = f"• **今日强弱**：{path_desc}{pm_hl}"

    rs20 = _opt_float(item.get("rs_20d"))
    if rs20 is None:
        rs_desc = "近一月对比大盘数据暂缺"
    elif rs20 >= 8.0:
        rs_desc = f"明显跑赢大盘（近一月强于大盘 {rs20:+.1f}%）"
    elif rs20 >= 2.0:
        rs_desc = f"小幅跑赢大盘（近一月强于大盘 {rs20:+.1f}%）"
    elif rs20 > -2.0:
        rs_desc = f"基本跟着大盘走（近一月和大盘差 {rs20:+.1f}%）"
    elif rs20 > -8.0:
        rs_desc = f"略微跑输大盘（近一月落后 {rs20:+.1f}%）"
    else:
        rs_desc = f"明显跑输大盘（近一月落后 {rs20:+.1f}%）"
    rs_line = f"• **近一月表现**：{rs_desc}"

    is_capped = (not is_inv) and (
        bool(item.get("ai_regime_capped"))
        or bool(
            (vr_snap.get("vix_hard_brake") or str(snapshot.get("market_regime") or "").upper() == "BEAR_DEFENSE")
            and l_raw is not None
            and l_wr is not None
            and (l_raw - l_wr) >= 5.0
        )
    )
    cap_txt = "（大盘太恐慌，系统已强制降档）" if is_capped else ""
    trend_lbl = str(item.get("trend_temperature_label") or "").strip()
    if not trend_lbl and l_wr is not None and s_wr is not None:
        try:
            from create_futu_terminal import classify_trend_temperature as _bot_classify_temp
            trend_lbl, _ = _bot_classify_temp(l_wr, s_wr)
        except Exception:
            trend_lbl = ""
    mirror_tag = str(item.get("mirror_note") or "").strip()
    trend_suffix = f"（{trend_lbl}）" if trend_lbl else ""
    mirror_suffix = f" [{mirror_tag}]" if mirror_tag else ""
    ai_line = f"• **AI 胜率**：做多参考胜率 **{_fmt_num(l_wr, 1, '%')}**{trend_suffix}{mirror_suffix}{cap_txt}"
    if res_suppressed and res_badge:
        ai_line += f" ｜ {res_badge}"

    exam_lines = [vwap_line, path_line, rs_line, ai_line]
    bear_inertia_on = bool(item.get("bear_inertia_active")) and (not is_inv)
    if bear_inertia_on:
        p15_t5 = _opt_float(item.get("p15_t5_pct"))
        if p15_t5 is not None:
            tc_bear_line = f"• **15日推演**：⛔ 空头惯性延续，已切入空头防守同境模式（T+5 悲观下沿 {_fmt_pct(p15_t5)}，暂缓盲目看涨反弹）"
        else:
            tc_bear_line = "• **15日推演**：⛔ 空头惯性延续，已切入空头防守同境模式（暂缓盲目看涨反弹）"
        exam_lines.append(tc_bear_line)

    fields = [
        {"name": "💰 价格" if not is_pts_tk else "📊 指数点位", "value": _strip_bare_hr_lines(price_text)[:1024], "inline": False},
        {"name": "🎯 怎么操作", "value": _strip_bare_hr_lines("\n".join(op_lines))[:1024], "inline": False},
        {"name": "🧱 关键价位" if not is_pts_tk else "🧱 关键点位", "value": _strip_bare_hr_lines("\n".join(levels_lines))[:1024], "inline": False},
        {
            "name": "📊 通俗体检",
            "value": _strip_bare_hr_lines("\n".join(exam_lines))[:1024],
            "inline": False,
        },
    ]
    if is_pts_tk:
        for _f_obj in fields:
            _f_obj["value"] = re.sub(
                r"\$([0-9,]+(?:\.[0-9]+)?)",
                lambda _m: f"{float(_m.group(1).replace(',', '')):,.2f}",
                _f_obj["value"],
            )

    return {
        "title": f"{stance_icon} {tk} · {name}（{cat}）"[:256],
        "description": _strip_bare_hr_lines(
            f"💬 一句话结论：**{one_liner}**\n"
            f"大盘环境：{_plain_regime_label(snapshot)} ｜ 天气：{snapshot.get('weather') or '稳健观察'}"
        ),
        "color": color,
        "fields": fields,
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


def build_def_embed_dict(
    payload: Optional[Dict[str, Any]] = None,
    snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
    api_url: str = "http://127.0.0.1:8789/api/macro_pulse",
) -> Dict[str, Any]:
    """构建 `/def` 防御因子动态撑压与普跌预警极简 Embed 字典。"""
    if discord_defensive_formatter is not None:
        try:
            doc = payload
            if doc is None:
                cache_dir = os.path.dirname(os.path.abspath(snapshot_path))
                doc = discord_defensive_formatter.fetch_unified_macro_risk(
                    api_url=api_url,
                    timeout=1.5,
                    cache_dir=cache_dir,
                )
            return discord_defensive_formatter.build_defensive_discord_embed(doc)
        except Exception:
            pass

    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "title": "🛡️ 防御因子 · 暂不可用",
        "description": "**状态提示**：防御因子与普跌数据正在刷新中，请稍后重试。",
        "color": 0x64748B,
        "timestamp": now_iso,
        "footer": {"text": "ZenoView · 芝诺视界"},
    }


def build_vix_embed_dict(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """构建 `/vix` 今天大盘安全吗？大白话诊断 Embed 字典。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()

    if not isinstance(snapshot, dict):
        return {
            "title": "⚡ 今天大盘安全吗？",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：主雷达正在刷新最新恐慌数据，请稍等片刻再查。"
            ),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    vr = snapshot.get("vix_regime") if isinstance(snapshot.get("vix_regime"), dict) else {}
    liq = snapshot.get("cross_market_liquidity") if isinstance(snapshot.get("cross_market_liquidity"), dict) else {}
    opx = snapshot.get("opex_shield") if isinstance(snapshot.get("opex_shield"), dict) else {}

    vix_state = str(vr.get("vix_state") or "UNAVAILABLE").upper()
    color_map = {
        "BACKWARDATION_BRAKE": 0xEF4444,
        "WASHOUT_BOTTOM_WINDOW": 0x10B981,
        "BOTTOM_PREMARKET_PREVIEW": 0xF59E0B,
        "ELEVATED_CAUTION": 0xF59E0B,
        "CALM": 0x38BDF8,
    }
    color = color_map.get(vix_state, 0x64748B)

    headline_map = {
        "BACKWARDATION_BRAKE": "市场非常恐慌，机构还在抢避险，今天管住手别抄底。",
        "WASHOUT_BOTTOM_WINDOW": "恐慌明显退潮，可以开始关注右侧抄底机会。",
        "BOTTOM_PREMARKET_PREVIEW": "盘前恐慌有降温苗头，但还没开正式盘不算数，等美东 09:30 开盘确认后再动手。",
        "ELEVATED_CAUTION": "市场情绪依然偏紧张，轻仓防守为主，别盲目重仓抄底。",
        "CALM": "大盘情绪平稳，按个股节奏正常操作即可。",
    }
    headline = headline_map.get(vix_state, "正在监测市场恐慌情绪，控制仓位按强弱选股。")

    vix_spot = _opt_float(vr.get("vix_spot"))
    vxn_spot = _opt_float(vr.get("vxn_spot"))
    spread_v = _opt_float(vr.get("vxn_vix_spread"))
    ratio_v = _opt_float(vr.get("vix_term_ratio"))
    tnx_v = _opt_float(vr.get("tnx_yield"))
    peak_v = _opt_float(vr.get("vix_10d_peak"))
    dd_v = _opt_float(vr.get("vix_drawdown_from_peak_pct"))

    if vix_spot is None:
        vix_mood = "暂无数据"
    elif vix_spot >= 30:
        vix_mood = "很慌"
    elif vix_spot >= 22:
        vix_mood = "偏紧张"
    elif vix_spot >= 16:
        vix_mood = "小有波动"
    else:
        vix_mood = "很平静"

    if spread_v is None:
        tech_mood = "科技股恐慌暂无数据"
    elif spread_v >= 4.0:
        tech_mood = "跌得比大盘狠"
    elif spread_v >= 2.0:
        tech_mood = "科技股比大盘更紧张"
    else:
        tech_mood = "和大盘情绪差不多"

    if ratio_v is None:
        term_plain = "远期恐慌数据暂缺"
    elif ratio_v >= 1.00:
        term_plain = f"短期比长期还慌（倒挂 {ratio_v:.2f}，还没跌透）"
    elif ratio_v >= 0.94:
        term_plain = f"短长期接近（比值 {ratio_v:.2f}，情绪还在消化）"
    else:
        term_plain = f"短期低于长期（比值 {ratio_v:.2f}，恐慌结构恢复正常）"

    peak_note = f" ｜ 近10天最高 {_fmt_num(peak_v, 1)}（已回落 {_fmt_num(dd_v, 1, '%')}）" if peak_v is not None else ""
    vix_lines = [
        f"• 大盘恐慌 **{_fmt_num(vix_spot, 1)}**（{vix_mood}）｜科技股恐慌 **{_fmt_num(vxn_spot, 1)}**（{tech_mood}）",
        f"• 短期 vs 长期：**{term_plain}**",
        f"• 10年美债利率：**{_fmt_num(tnx_v, 2, '%')}**{peak_note}",
    ]

    if vix_state == "BACKWARDATION_BRAKE":
        gate_lines = [
            "• **波段抄底**：🔴 **红灯停** — 机构还在抢短期避险，需等恐慌比值回落到 0.97 以下、并从高点明显回落后再亮灯",
            "• **日内抢反弹**：🔴 **禁止抄底** — 短期倒挂踩踏期极易接在半山腰",
        ]
    elif vix_state == "WASHOUT_BOTTOM_WINDOW":
        gate_lines = [
            "• **波段抄底**：🟢 **绿灯亮了** — 恐慌已从高位明显退潮且结构恢复正常，可留意抗跌龙头右侧机会",
            "• **日内抢反弹**：🟢 **允许参与** — 可依托均价线和支撑位顺势低吸",
        ]
    elif vix_state == "BOTTOM_PREMARKET_PREVIEW":
        gate_lines = [
            "• **波段抄底**：🟡 **黄灯预热** — 盘前恐慌看着在降温，但远期合约还没开盘，需等美东 09:30 开正式盘确认才算亮灯",
            "• **日内抢反弹**：🟡 **等开盘** — 美东 09:30 开盘后再动手，盘前不提前抢跑",
        ]
    elif vix_state == "ELEVATED_CAUTION":
        gate_lines = [
            "• **波段抄底**：🟡 **黄灯等待** — 恐慌还没彻底消退，还差自高点继续回落并稳在 0.97 以下的确认",
            "• **日内抢反弹**：🟡 **轻仓挑强** — 只做明显强于大盘的票，破位弱股不接刀",
        ]
    else:
        gate_lines = [
            "• **波段抄底**：⚪ **无需避险刹车** — 大盘没有系统性恐慌，按个股自身买点正常操作",
            "• **日内抢反弹**：🟢 **正常允许** — 关注均价线附近低吸节奏即可",
        ]

    hyg_5d = _opt_float(liq.get("hyg_ief_5d_pct"))
    dxy_5d = _opt_float(liq.get("dxy_5d_pct"))
    jpy_5d = _opt_float(liq.get("usdjpy_5d_pct"))

    if hyg_5d is None:
        hyg_plain = "暂无近5天数据"
    elif hyg_5d <= -0.8:
        hyg_plain = "资金明显在躲风险"
    elif hyg_5d >= 0.8:
        hyg_plain = "资金愿意买风险资产"
    else:
        hyg_plain = "风险偏好大致平稳"

    if dxy_5d is None:
        dxy_plain = "变动不大"
    elif dxy_5d >= 0.8:
        dxy_plain = "美元走强，场外资金偏紧"
    elif dxy_5d <= -0.8:
        dxy_plain = "美元走弱，资金压力缓和"
    else:
        dxy_plain = "波动温和"

    if jpy_5d is None:
        jpy_plain = "平稳"
    elif jpy_5d <= -1.2:
        jpy_plain = "日元急升，小心套息资金撤退"
    else:
        jpy_plain = "走势平稳"

    if opx.get("active"):
        kind_cn = "四巫日" if opx.get("is_quad_witching") else "月度期权到期日"
        when_cn = "今天" if str(opx.get("timing") or "").upper() == "TODAY" else "明天"
        opx_line = f"• **期权到期日提醒**：⚠️ {when_cn}是{kind_cn}，尾盘容易剧烈波动，小心冲高回落假突破"
    else:
        kind_cn = "四巫日" if opx.get("next_is_quad_witching") else "月度期权到期日"
        days_s = opx.get("days_to_opex", "--")
        opx_line = f"• **期权到期日提醒**：距下次{kind_cn}（{opx.get('next_opex_date') or '--'}）还有 **{days_s} 天**，近期暂无到期扰动"

    liq_lines = [
        f"• **高收益债偏好（跌 = 资金在躲风险）**：近5天 `{_fmt_pct(hyg_5d)}`（{hyg_plain}）",
        f"• **美元指数**：{_fmt_num(liq.get('dxy_spot'))}（近5天 `{_fmt_pct(dxy_5d)}`，{dxy_plain}）｜**日元**：{_fmt_num(liq.get('usdjpy_spot'))}（近5天 `{_fmt_pct(jpy_5d)}`，{jpy_plain}）",
        opx_line,
    ]
    mt = snapshot.get("market_temperature") if isinstance(snapshot.get("market_temperature"), dict) else {}
    futs = snapshot.get("futures") if isinstance(snapshot.get("futures"), dict) else (mt.get("futures") if isinstance(mt.get("futures"), dict) else {})
    if mt or futs:
        nq_i = futs.get("NQ=F") if isinstance(futs.get("NQ=F"), dict) else {}
        es_i = futs.get("ES=F") if isinstance(futs.get("ES=F"), dict) else {}
        nq_p = _fmt_pct(_opt_float(nq_i.get("pct_chg")))
        es_p = _fmt_pct(_opt_float(es_i.get("pct_chg")))
        mb_s = _fmt_num(_opt_float(mt.get("macro_bubble_score")), 0)
        ib_s = _fmt_num(_opt_float(mt.get("intraday_bubble_score")), 0)
        mbt_s = _fmt_num(_opt_float(mt.get("macro_bottom_score")), 0)
        ibt_s = _fmt_num(_opt_float(mt.get("intraday_bottom_score")), 0)
        lock_s = "🔒" if (mt.get("knife_catch_locked") or mt.get("intraday_knife_catch_locked")) else ""
        liq_lines.append(
            f"• **期货先导 (NQ/ES)**：纳指 `{nq_p}` ｜ 标普 `{es_p}` ｜ **泡沫/抄底双温**：泡沫 **{mb_s}/{ib_s}** · 抄底 **{mbt_s}/{ibt_s}{lock_s}**（查详情用 `/temp`）"
        )

    return {
        "title": "⚡ 今天大盘安全吗？",
        "description": _strip_bare_hr_lines(
            f"💬 一句话结论：**{headline}**\n"
            f"大盘环境：{_plain_regime_label(snapshot)} ｜ 天气：**{snapshot.get('weather') or '观察中'}**"
        ),
        "color": color,
        "fields": [
            {"name": "🌡️ 恐慌温度", "value": _strip_bare_hr_lines("\n".join(vix_lines))[:1024], "inline": False},
            {"name": "🚦 抄底灯亮了吗", "value": _strip_bare_hr_lines("\n".join(gate_lines))[:1024], "inline": False},
            {"name": "🌊 场外资金风向", "value": _strip_bare_hr_lines("\n".join(liq_lines))[:1024], "inline": False},
        ],
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


def build_temp_embed_dict(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """构建 `/temp` 大盘与日内泡沫/抄底双温度计及股指期货先导大白话诊断 Embed 字典。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()

    if not isinstance(snapshot, dict):
        return {
            "title": "🌡️ 大盘泡沫与抄底温度计（不含BTC）",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：主雷达正在刷新最新股指期货与温度计数据，请稍等片刻再查。"
            ),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    mt = snapshot.get("market_temperature") if isinstance(snapshot.get("market_temperature"), dict) else {}
    futs = snapshot.get("futures") if isinstance(snapshot.get("futures"), dict) else (mt.get("futures") if isinstance(mt.get("futures"), dict) else {})
    if not mt and not futs:
        return {
            "title": "🌡️ 大盘泡沫与抄底温度计（不含BTC）",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：当前快照尚未写入最新温度计数据，等待主雷达下一轮刷新后即可查看。"
            ),
            "color": 0x64748B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    mb = _opt_float(mt.get("macro_bubble_score"))
    ib = _opt_float(mt.get("intraday_bubble_score"))
    mbt = _opt_float(mt.get("macro_bottom_score"))
    ibt = _opt_float(mt.get("intraday_bottom_score"))
    macro_locked = bool(mt.get("knife_catch_locked", False))
    intra_locked = bool(mt.get("intraday_knife_catch_locked", False))
    src_tag = str(mt.get("source_tag") or "期货实时")
    headline = str(mt.get("headline_cn") or "按温度计强弱与均价线节奏控制仓位，不盲目追高或接刀。")

    if macro_locked or intra_locked or (mb is not None and mb >= 80.0) or (ib is not None and ib >= 75.0):
        color = 0xEF4444
    elif (mbt is not None and mbt >= 65.0) or (ibt is not None and ibt >= 65.0):
        color = 0x10B981
    elif (mb is not None and mb >= 65.0) or (ib is not None and ib >= 60.0):
        color = 0xF59E0B
    else:
        color = 0x38BDF8

    nq = futs.get("NQ=F") if isinstance(futs.get("NQ=F"), dict) else {}
    es = futs.get("ES=F") if isinstance(futs.get("ES=F"), dict) else {}

    def _fmt_fut_line(label: str, item: Dict[str, Any]) -> str:
        px = _opt_float(item.get("last"))
        pct = _opt_float(item.get("pct_chg"))
        vdiff = _opt_float(item.get("vwap_diff_pct"))
        stag = str(item.get("status_tag") or "24H 期货实时")
        px_s = f"{px:,.2f}" if px is not None else "--"
        return f"• **{label}**：`{px_s}`（`{_fmt_pct(pct)}`）｜ 相对24H均价线 `{_fmt_pct(vdiff)}` ｜ {stag}"

    fut_lines = [
        _fmt_fut_line("纳指100期货 (NQ=F)", nq),
        _fmt_fut_line("标普500期货 (ES=F)", es),
    ]

    ib_note = str(mt.get("intraday_bubble_note") or "").strip()
    ib_note_suffix = f"（{ib_note}）" if ib_note else ""
    bubble_lines = [
        f"• **大盘整体泡沫**：**{_fmt_num(mb, 1)} / 100** — {mt.get('macro_bubble_tier') or '正常健康'}",
        f"• **日内泡沫（{src_tag}）**：**{_fmt_num(ib, 1)} / 100** — {mt.get('intraday_bubble_tier') or '日内无追高泡沫'}{ib_note_suffix}",
    ]

    lock_tag_m = " 🔒（倒挂/阴跌硬接刀锁生效，封顶 ≤50）" if macro_locked else ""
    lock_tag_i = " 🔒（硬接刀锁生效，封顶 ≤50）" if intra_locked else ""
    id_note = str(mt.get("intraday_dip_note") or "").strip()
    id_note_suffix = f"（{id_note}）" if id_note else ""
    bottom_lines = [
        f"• **大盘整体抄底**：**{_fmt_num(mbt, 1)} / 100** — {mt.get('macro_bottom_tier') or '未到抄底区'}{lock_tag_m}",
        f"• **日内抄底（{src_tag}）**：**{_fmt_num(ibt, 1)} / 100** — {mt.get('intraday_bottom_tier') or '日内未见超卖抄底点'}{id_note_suffix}{lock_tag_i}",
    ]

    return {
        "title": "🌡️ 大盘泡沫与抄底温度计（纯美股 · 不含BTC）",
        "description": _strip_bare_hr_lines(
            f"💬 一句话结论：**{headline}**\n"
            f"统计口径：仅计纯美股核心指数与股票（严格剔除加密、黄金、美债与反向标的）｜ 日内数据源：**{src_tag}**"
        ),
        "color": color,
        "fields": [
            {"name": "📡 股指期货先导 (NQ=F / ES=F)", "value": _strip_bare_hr_lines("\n".join(fut_lines))[:1024], "inline": False},
            {"name": "🔥 泡沫评分（高分防追高）", "value": _strip_bare_hr_lines("\n".join(bubble_lines))[:1024], "inline": False},
            {"name": "🧲 抄底指数（右侧解禁才动手）", "value": _strip_bare_hr_lines("\n".join(bottom_lines))[:1024], "inline": False},
        ],
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


AI_OWNER_DENY_MSG = "🔒 此指令仅限雷达管理员本人使用"
AI_COOLDOWN_SECONDS = 10.0


def build_ai_embed_dict(
    target: str,
    brief_result: Optional[Dict[str, Any]],
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建 `/ai` 管理员私有 AI 首席策略师大白话剧本 Embed 字典。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()
    tk = str(target or "OVERVIEW").strip().upper()
    meta_map = {
        "OVERVIEW": "大盘全景",
        "QQQ": "QQQ (纳指 100)",
        "SPY": "SPY / VOO (标普500 · 走势100%同步)",
        "SOXX": "SOXX (半导体 ETF)",
        "KOSPI": "KOSPI (韩国综合指数 · 点数无$)",
    }
    title_lbl = meta_map.get(tk, tk)
    res = brief_result if isinstance(brief_result, dict) else {}
    status = str(res.get("status") or "ERROR").upper()
    risk_locked = bool(res.get("risk_lock_active", False))
    provider_used = str(res.get("provider_used") or "未配置")
    upd_et = str(res.get("updated_at_et") or "")
    upd_kst = str(res.get("updated_at_kst") or "")
    body_txt = str(res.get("text") or "").strip()

    if status != "OK" or not body_txt:
        err_short = str(res.get("error_short") or "").strip()
        err_suffix = f"（原因：{err_short}）" if err_short else ""
        err_hint = (
            "尚未配置 GEMINI_API_KEY 或 DEEPSEEK_API_KEY，请在服务端 .env 配置后重试。"
            if status == "UNCONFIGURED"
            else f"当前大模型接口临时繁忙或暂无缓存{err_suffix}，请稍后重试（或切换另一引擎）。"
        )
        return {
            "title": f"🧠 AI 首席策略师 · {title_lbl}",
            "description": _strip_bare_hr_lines(f"💬 一句话结论：{err_hint}"),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": f"引擎: {provider_used} ｜ {footer_txt}"},
        }

    lock_badge = "⛔ 硬风控锁生效中（严禁左侧抄底）" if risk_locked else "🛡️ 硬风控监控正常"
    color = 0xEF4444 if risk_locked else 0x38BDF8
    ts_line = f"{upd_et}" + (f" / {upd_kst}" if upd_kst else "")
    desc = _strip_bare_hr_lines(
        f"**{lock_badge}** ｜ 引擎：`{provider_used}` ｜ 更新：`{ts_line or '刚刚'}`\n\n{body_txt}"
    )[:4000]
    return {
        "title": f"🧠 AI 首席策略师 · {title_lbl}",
        "description": desc,
        "color": color,
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


def handle_ai_command_request(
    user_id: Any,
    target: str = "OVERVIEW",
    engine: str = "auto",
    refresh: bool = True,
    snapshot: Optional[Dict[str, Any]] = None,
    cache_path: Optional[str] = None,
    env_path: Optional[str] = None,
    env_override: Optional[Dict[str, str]] = None,
    http_post_fn: Any = None,
) -> Dict[str, Any]:
    """纯函数封装 `/ai` 权限白名单校验 + 缓存/实时双引擎调用（严格白名单前拦截，未授权 0 次调用 LLM）。"""
    if ai_commentary_engine is None:
        return {
            "allowed": False,
            "ephemeral": True,
            "message": "❌ AI 解盘引擎模块未加载。",
            "embed": None,
        }
    if not ai_commentary_engine.is_discord_owner(user_id, env_path=env_path, env_override=env_override):
        return {
            "allowed": False,
            "ephemeral": True,
            "message": AI_OWNER_DENY_MSG,
            "embed": None,
        }

    tk = str(target or "OVERVIEW").strip().upper()
    if tk not in ai_commentary_engine.VALID_TARGETS:
        tk = "OVERVIEW"
    cpath = cache_path or ai_commentary_engine.DEFAULT_CACHE_PATH

    if not refresh:
        cached = ai_commentary_engine.load_ai_commentary_cache(cpath)
        items = cached.get("items") if isinstance(cached.get("items"), dict) else {}
        if isinstance(items.get(tk), str) and items.get(tk).strip():
            tk_locked, tk_reasons = ai_commentary_engine.evaluate_risk_lock(snapshot, target=tk)
            res_obj = {
                "status": "OK",
                "target": tk,
                "text": ai_commentary_engine.apply_post_risk_safety_net(items[tk], risk_lock_active=tk_locked),
                "provider_used": f"{cached.get('provider_used') or '缓存'} (缓存)",
                "risk_lock_active": tk_locked or bool(cached.get("risk_lock_active", False)),
                "risk_lock_reasons": tk_reasons or cached.get("risk_lock_reasons", []),
                "updated_at_et": cached.get("updated_at_et", ""),
                "updated_at_kst": cached.get("updated_at_kst", ""),
            }
            return {
                "allowed": True,
                "ephemeral": None,
                "message": "",
                "embed": build_ai_embed_dict(tk, res_obj, snapshot=snapshot),
                "result": res_obj,
            }

    res_obj = ai_commentary_engine.generate_single_brief(
        target=tk,
        snapshot=snapshot,
        provider=engine,
        env_path=env_path,
        env_override=env_override,
        http_post_fn=http_post_fn,
        cache_path=cpath,
        write_back_cache=True,
    )
    return {
        "allowed": True,
        "ephemeral": None,
        "message": "",
        "embed": build_ai_embed_dict(tk, res_obj, snapshot=snapshot),
        "result": res_obj,
    }


def handle_aichat_command_request(
    question: str,
    *,
    requester_name: str = "",
    env_path: Optional[str] = None,
    env_override: Optional[Dict[str, str]] = None,
    http_post_fn: Any = None,
    search_fn: Any = None,
    quote_fn: Any = None,
    enable_web_search: bool = True,
    daily_limit: int = AICHAT_DAILY_LIMIT,
) -> Dict[str, Any]:
    """纯函数封装 `/aichat` 通用 DeepSeek 问答（含输入校验、每日配额护栏、失败退还额度、零敏感信息）。"""
    now_iso = datetime.now(timezone.utc).isoformat()
    clean_q = " ".join(str(question or "").strip().split())
    if not clean_q:
        return {
            "ok": False,
            "reason": "empty_question",
            "embed": {
                "title": "❓ 请输入你想问的问题",
                "description": "示例：`/aichat question: 解释一下什么是期权隐含波动率`",
                "color": 0xF59E0B,
                "timestamp": now_iso,
            },
        }
    if len(clean_q) > AICHAT_MAX_QUESTION_LEN:
        clean_q = clean_q[:AICHAT_MAX_QUESTION_LEN]

    if ai_commentary_engine is None:
        return {
            "ok": False,
            "reason": "engine_unavailable",
            "embed": {
                "title": "🤖 DeepSeek AI 问答",
                "description": "❌ AI 对话模块暂未加载，请稍后再试。",
                "color": 0xEF4444,
                "timestamp": now_iso,
            },
        }

    allowed, used, lim, date_kst = _consume_aichat_daily_quota(daily_limit=daily_limit)
    if not allowed:
        return {
            "ok": False,
            "reason": "daily_limit_exceeded",
            "used": used,
            "limit": lim,
            "embed": {
                "title": "⏳ 今日全群 /aichat 额度已达上限",
                "description": (
                    f"今日全群已使用 **{used}/{lim}** 次问答，将于韩国时间明日 `00:00 KST` 自动重置。"
                ),
                "color": 0xF59E0B,
                "timestamp": now_iso,
            },
        }

    target_env = env_path or DEFAULT_ENV_PATH
    res = ai_commentary_engine.ask_deepseek_general_chat(
        clean_q,
        max_tokens=4096,
        timeout=60,
        model_override="deepseek-flash",
        reasoning_effort="high",
        enable_web_search=enable_web_search,
        env_path=target_env,
        env_override=env_override,
        http_post_fn=http_post_fn,
        search_fn=search_fn,
        quote_fn=quote_fn,
    )
    if not res.get("ok"):
        _refund_aichat_daily_quota(date_kst)
        err_code = str(res.get("error") or "unknown")
        hint = (
            "服务端尚未配置 `DEEPSEEK_API_KEY`，请联系管理员检查配置。"
            if err_code == "missing_deepseek_key"
            else f"DeepSeek 接口临时繁忙或超时（`{err_code}`），本次未扣减额度，请稍后再试。"
        )
        return {
            "ok": False,
            "reason": err_code,
            "embed": {
                "title": "🤖 DeepSeek AI 问答暂时不可用",
                "description": hint,
                "color": 0xF59E0B,
                "timestamp": now_iso,
                "footer": {"text": f"{res.get('provider_label') or 'DeepSeek'} · 通用问答"},
            },
        }

    q_preview = clean_q if len(clean_q) <= 180 else (clean_q[:177] + "...")
    ans_txt = str(res.get("answer") or "").strip()
    if len(ans_txt) > AICHAT_MAX_ANSWER_CHARS:
        ans_txt = ans_txt[: AICHAT_MAX_ANSWER_CHARS - 12].rstrip() + "\n...(已截断)"

    asker = str(requester_name or "").strip()
    asker_prefix = f"**提问（{asker}）**：" if asker else "**提问**："
    desc = _strip_bare_hr_lines(f"{asker_prefix}{q_preview}\n\n{ans_txt}")[:4000]
    provider_lbl = str(res.get("provider_label") or "DeepSeek V4.1 Flash")
    hits = int(res.get("search_hits") or 0)
    q_hits = int(res.get("quote_hits") or 0)
    src = str(res.get("search_source") or "")
    tags = ["深度思考"]
    if q_hits > 0:
        tags.append("实时行情")
    if res.get("web_searched") and hits > 0:
        tags.append(f"Tavily联网 {hits} 条" if src == "tavily" else f"已联网 {hits} 条")
    mode_tag = f"{provider_lbl} ({' · '.join(tags)})"
    return {
        "ok": True,
        "used": used,
        "limit": lim,
        "result": res,
        "embed": {
            "title": "🤖 DeepSeek AI 问答",
            "description": desc,
            "color": 0x38BDF8,
            "timestamp": now_iso,
            "footer": {"text": f"{mode_tag} · 今日全群额度 {used}/{lim} · 仅供参考"},
        },
    }


def build_top5_embed_dict(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """构建 `/top5` 大盘震荡期最抗跌的 5 只票（紧凑 2 行防折行、休市统一用正规盘数据）。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()

    if not isinstance(snapshot, dict):
        return {
            "title": "🛡️ 大盘震荡期最抗跌的 5 只票",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：主雷达正在刷新最新排名，请稍等片刻再查。"
            ),
            "color": 0xF59E0B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    top5 = snapshot.get("resilient_leaders_top5")
    if not isinstance(top5, list) or not top5:
        return {
            "title": "🛡️ 大盘震荡期最抗跌的 5 只票",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：现在没有同时抗跌又走稳的股票，先管住手等机会。\n"
                "已自动排除反向做空、黄金、国债、比特币和刚暴跌的股票，目前无标的达标。"
            ),
            "color": 0x64748B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    sess_code = str(snapshot.get("session_code") or "").strip().upper()
    is_closed_rth = sess_code in (
        "POST_MARKET", "AFTER_HOURS", "WEEKEND", "WEEKEND_CLOSED",
        "HOLIDAY", "MAINTENANCE_PAUSE", "OVERNIGHT", "OVERNIGHT_23X5",
    )
    px_lbl = "收" if is_closed_rth else ("盘前" if sess_code == "PRE_MARKET" else "现")

    rows: List[str] = []
    for idx, ld in enumerate(top5[:5], 1):
        tk = str(ld.get("ticker") or "--")
        name = str(ld.get("name") or tk)
        cat = str(ld.get("cat") or "")
        px_val = ld.get("rth_close") if (is_closed_rth and ld.get("rth_close") is not None) else ld.get("price")
        pct_val = ld.get("rth_pct") if (is_closed_rth and ld.get("rth_pct") is not None) else ld.get("pct")
        px_s = _fmt_price(px_val)
        pct_num = _opt_float(pct_val) or 0.0
        pct_s = _fmt_pct(pct_num)
        exc_num = _opt_float(ld.get("excess_vs_spy")) or 0.0
        exc_word = f"比大盘强 {exc_num:+.1f}%" if exc_num >= 0 else f"比大盘弱 {exc_num:+.1f}%"

        rs_num = _opt_float(ld.get("rs_20d")) or 0.0
        if rs_num >= 8.0:
            month_str = "近一月强势"
        elif rs_num >= 2.0:
            month_str = "近一月偏强"
        elif rs_num > -2.0:
            month_str = "近一月平稳"
        else:
            month_str = "近一月偏弱"

        if not is_closed_rth and sess_code == "REGULAR" and ld.get("above_vwap"):
            short_badge = "站稳均价"
        elif pct_num > 0:
            short_badge = "正涨幅"
        elif exc_num > 0.3:
            short_badge = "强于大盘"
        else:
            short_badge = "相对抗跌"

        cat_part = f"（{cat}）" if cat else ""
        rows.append(
            f"**{idx}. {tk}** {name}{cat_part} · {short_badge}\n"
            f"{px_lbl} {px_s} ({pct_s})｜{exc_word}｜{month_str}"
        )

    return {
        "title": "🛡️ 大盘震荡期最抗跌的 5 只票",
        "description": _strip_bare_hr_lines(
            "💬 一句话结论：大盘恐慌时，这 5 只股票最抗跌、资金还在买（已自动排除反向做空和黄金国债）：\n\n"
            + "\n\n".join(rows)
        ),
        "color": 0x10B981,
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


def build_ledger_embed_dict(
    ledger_path: Optional[str] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建 `/ledger` 最近 30 天提醒准不准？大白话战绩摘要 Embed 字典。"""
    footer_txt = _build_footer_text(snapshot)
    now_iso = datetime.now(timezone.utc).isoformat()
    target_ledger = ledger_path or DEFAULT_LEDGER_PATH

    if signal_ledger is None:
        return {
            "title": "📒 最近 30 天提醒准不准？",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：记账本模块暂时未加载，稍后再试。"
            ),
            "color": 0x64748B,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    summary = signal_ledger.get_recent_summary(days=30, max_recent=5, ledger_path=target_ledger)
    total_rec = int(summary.get("total_records") or 0)

    if total_rec == 0:
        return {
            "title": "📒 最近 30 天提醒准不准？",
            "description": _strip_bare_hr_lines(
                "💬 一句话结论：📒 账本已就绪，从下周第一条实盘提醒开始自动记账复盘\n\n"
                "之后主雷达每发一条实盘提醒，系统都会悄悄记上一笔，并在 1 小时后、当天收盘、第 3 天和第 5 天自动核对涨跌，"
                "把**做多提醒准不准**和**提醒别抄底拦得准不准**分开算账。"
            ),
            "color": 0x38BDF8,
            "timestamp": now_iso,
            "footer": {"text": footer_txt},
        }

    long_wr = summary.get("long_win_rate_pct")
    long_wr_s = f"**{long_wr:.1f}%**（{summary.get('long_wins', 0)}/{summary.get('long_settled', 0)} 次做对）" if long_wr is not None else "待结算"
    def_eff = summary.get("defense_eff_rate_pct")
    def_eff_s = f"**{def_eff:.1f}%**（{summary.get('defense_hits', 0)}/{summary.get('defense_settled', 0)} 次拦对）" if def_eff is not None else "暂无/待结算"

    long_head = f"{long_wr:.0f}%" if long_wr is not None else "待结算"
    def_head = f"{def_eff:.0f}%" if def_eff is not None else "待结算"

    kpi_lines = [
        f"💬 一句话结论：最近 30 天发了 {total_rec} 次提醒，做多胜率 {long_head}，拦住别抄底有效率 {def_head}。\n",
        f"• **最近 30 天发了**：**{total_rec} 次提醒**（已核对 {summary.get('settled_total', 0)} 次）",
        f"• 📈 **做多提醒准不准**（{summary.get('long_total', 0)} 次）：胜率 {long_wr_s}",
        f"• 🛡️ **提醒别抄底拦得准不准**（{summary.get('defense_total', 0)} 次）：拦截有效率 {def_eff_s}",
    ]

    recent_lines: List[str] = []
    for rec in (summary.get("recent_records") or [])[:5]:
        is_def = (rec.get("direction") == "BEAR_DEFENSE")
        dir_tag = "🛡️ 提醒别抄底" if is_def else "📈 做多提醒"
        hit_v = rec.get("hit")
        res_icon = "✅" if hit_v is True else ("❌" if hit_v is False else "⏳")
        eod_s = _fmt_pct(rec.get("ret_eod_pct"))
        t3_s = _fmt_pct(rec.get("ret_t3_pct"))
        recent_lines.append(
            f"{res_icon} {rec.get('date_et')} · **{rec.get('ticker')}**（{dir_tag} · {rec.get('signal_label_cn')}）\n"
            f"提醒价 {_fmt_price(rec.get('entry_price'))}｜当天收盘 {eod_s}｜3天后 {t3_s}"
        )

    return {
        "title": "📒 最近 30 天提醒准不准？",
        "description": _strip_bare_hr_lines("\n".join(kpi_lines)),
        "color": 0x10B981 if (long_wr is not None and long_wr >= 50.0) else 0x38BDF8,
        "fields": [
            {
                "name": "📝 最近 5 条提醒战绩",
                "value": _strip_bare_hr_lines("\n".join(recent_lines))[:1024] if recent_lines else "暂无明细",
                "inline": False,
            }
        ],
        "timestamp": now_iso,
        "footer": {"text": footer_txt},
    }


def build_copy_embed_dict(
    copy_ledger_path: str = DEFAULT_COPY_LEDGER_PATH,
    kol_ledger_path: str = DEFAULT_KOL_COPY_LEDGER_PATH,
    snapshot: Optional[Dict[str, Any]] = None,
    snapshot_path: Optional[str] = None,
) -> Dict[str, Any]:
    """V5.5 `/copy` 命令只读视图：同台对比展示 V5.4 稳健轨 vs V5.5 激进 KOL 狙击轨账本。"""
    if copy_trade_kol_engine is not None:
        snap_doc = snapshot if isinstance(snapshot, dict) else (load_radar_snapshot(snapshot_path) if snapshot_path else {})
        kol_idle_reason = str((snap_doc or {}).get("kol_idle_reason") or "").strip()
        return copy_trade_kol_engine.build_dual_track_copy_embed_dict(
            steady_path=copy_ledger_path,
            kol_path=kol_ledger_path,
            kol_idle_reason=kol_idle_reason,
        )
    if copy_trade_engine is None:
        return {
            "title": "📒 $1,000 双轨模拟跟单账本",
            "description": "⚠️ 模拟跟单引擎未加载，请检查 copy_trade_engine.py。",
            "color": 0xF59E0B,
        }
    return copy_trade_engine.build_copy_trade_embed_dict(ledger_path=copy_ledger_path)


def build_mark_embed_dict(
    watch_path: str = DEFAULT_MARK_WATCH_PATH,
    live_quotes_path: str = DEFAULT_LIVE_QUOTES_PATH,
    snapshot: Optional[Dict[str, Any]] = None,
    snapshot_path: Optional[str] = DEFAULT_SNAPSHOT_PATH,
) -> Dict[str, Any]:
    """
    `/mark` 命令与 `🔄 一键刷新` 按钮纯只读视图：
    严格只读本地 `mark_t_watch_state.json` + `live_quotes.json` (10s 实时跳价) + `latest_radar_snapshot.json`，
    绝不发起任何外部行情 HTTP 请求，按距买点由近到远排序展示实时价与触发状态。
    """
    def _rd_json(p: Optional[str]) -> Dict[str, Any]:
        if not p or not os.path.exists(p):
            return {}
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _flt(v: Any) -> Optional[float]:
        try:
            if v is None or v == "" or isinstance(v, bool):
                return None
            fv = float(v)
            return fv if math.isfinite(fv) else None
        except Exception:
            return None

    def _fpx(v: Optional[float]) -> str:
        return f"${v:,.2f}" if v is not None else "--"

    try:
        from zoneinfo import ZoneInfo
        kst_tz = ZoneInfo("Asia/Seoul")
    except Exception:
        from datetime import timedelta
        kst_tz = timezone(timedelta(hours=9))
    now_kst = datetime.now(kst_tz).strftime("%m-%d %H:%M:%S KST")

    st = _rd_json(watch_path)
    items = st.get("items") if isinstance(st.get("items"), dict) else {}
    if not items:
        return {
            "title": "📋 Mark 今日正T 实时点位看板",
            "description": "当前尚未录入今日 Mark 点位。管理员在 `#mark提示` 粘贴点位后即可在此一键刷新实时价。",
            "color": 0x64748B,
            "footer": {"text": f"纯只读实时看板 · 刷新于 {now_kst}"},
        }

    lq = _rd_json(live_quotes_path)
    lq_map = lq.get("q") or lq.get("quotes") or {}
    snap_doc = snapshot if isinstance(snapshot, dict) else _rd_json(snapshot_path)
    snap_tickers = snap_doc.get("tickers") if isinstance(snap_doc.get("tickers"), dict) else {}
    session_code = str(lq.get("session") or snap_doc.get("session_code") or "REGULAR").upper()

    sess_cn_map = {
        "REGULAR": "常规盘",
        "PRE_MARKET": "盘前",
        "POST_MARKET": "盘后",
        "AFTER_HOURS": "盘后",
        "OVERNIGHT": "官方夜盘 23/5",
        "OVERNIGHT_23X5": "官方夜盘 23/5",
        "MAINTENANCE_PAUSE": "维护休市",
        "WEEKEND": "休市参考",
        "WEEKEND_CLOSED": "休市参考",
        "HOLIDAY": "休市参考",
    }
    sess_lbl = sess_cn_map.get(session_code, "实时价")

    rows: List[Tuple[int, float, str]] = []
    triggered_buy_cnt = 0
    near_buy_cnt = 0

    for tk_raw, w in items.items():
        if not isinstance(w, dict):
            continue
        tk = str(tk_raw).upper()
        buy_p = _flt(w.get("buy"))
        sell_p = _flt(w.get("sell"))
        stop_p = _flt(w.get("stop"))

        lq_it = lq_map.get(tk) if isinstance(lq_map, dict) else None
        s_it = snap_tickers.get(tk) if isinstance(snap_tickers, dict) else None

        px = None
        if isinstance(lq_it, dict) or isinstance(s_it, dict):
            reg_p = _flt((lq_it or {}).get("p")) or _flt((s_it or {}).get("last"))
            ext_p = _flt((lq_it or {}).get("ep")) or _flt((s_it or {}).get("ext_price"))
            if session_code == "REGULAR":
                px = reg_p if (reg_p and reg_p > 0) else ext_p
            else:
                px = ext_p if (ext_p and ext_p > 0) else reg_p
        if px is None:
            px = _flt(w.get("last_price")) or _flt(w.get("init_price"))

        buy_tr = bool(w.get("buy_triggered"))
        sell_tr = bool(w.get("sell_triggered"))
        stop_tr = bool(w.get("stop_triggered"))

        dist_buy = ((px - buy_p) / buy_p * 100.0) if (px and buy_p and buy_p > 0) else None
        dist_sell = ((sell_p - px) / px * 100.0) if (px and sell_p and px > 0) else None

        if stop_tr:
            prio, sort_k = 4, 999.0
            icon, status_txt = "🔴", "已触止损"
        elif sell_tr:
            prio, sort_k = 3, 998.0
            icon, status_txt = "🟣", "已止盈落袋"
        elif buy_tr:
            prio, sort_k = 0, (dist_sell if dist_sell is not None else 0.0)
            triggered_buy_cnt += 1
            extra_s = f"距卖 `{dist_sell:+.2f}%`" if dist_sell is not None else ""
            icon, status_txt = "🟢", f"已触买点 {extra_s}".strip()
        elif dist_buy is not None and dist_buy <= 1.5:
            prio, sort_k = 1, dist_buy
            near_buy_cnt += 1
            icon, status_txt = "🔥", f"距买 `{dist_buy:+.2f}%`"
        elif dist_buy is not None:
            prio, sort_k = 2, dist_buy
            icon, status_txt = "⏳", f"距买 `{dist_buy:+.2f}%`"
        else:
            prio, sort_k = 2, 999.0
            icon, status_txt = "⏳", "待触发"

        q_tag = ""
        if isinstance(s_it, dict):
            s2_v = _flt(s_it.get("s2"))
            if s2_v:
                q_tag = f"｜量化 S2 `{_fpx(s2_v)}`"
        else:
            q_tag = "｜池外标的"

        line = (
            f"{icon} **{tk}**｜{sess_lbl} `{_fpx(px)}` · {status_txt}\n"
            f"└ 买 `{_fpx(buy_p)}` · 卖 `{_fpx(sell_p)}` · 损 `{_fpx(stop_p)}`{q_tag}"
        )
        rows.append((prio, sort_k, line))

    rows.sort(key=lambda x: (x[0], x[1]))
    summary_bits = [f"共 `{len(rows)}` 只", f"当前时段：`{sess_lbl}`"]
    if triggered_buy_cnt:
        summary_bits.append(f"🟢 已触买 `{triggered_buy_cnt}` 只")
    if near_buy_cnt:
        summary_bits.append(f"🔥 逼近买点(≤1.5%) `{near_buy_cnt}` 只")

    desc = " ｜ ".join(summary_bits) + "\n\n" + "\n".join(r[2] for r in rows)
    if len(desc) > 3950:
        desc = desc[:3940] + "\n..."

    color = 0x10B981 if triggered_buy_cnt else (0xF59E0B if near_buy_cnt else 0x3B82F6)
    return {
        "title": "🎯 Mark 今日正T 实时点位看板",
        "description": desc,
        "color": color,
        "footer": {"text": f"10s 实时跳价 · 刷新于 {now_kst} · 点下方按钮原地刷新"},
    }


def _embed_from_dict(embed_dict: Dict[str, Any]):
    if discord is None:
        return embed_dict
    return discord.Embed.from_dict(embed_dict)


if _DISCORD_PY_AVAILABLE:

    class MarkRefreshView(discord.ui.View):
        """持久化一键刷新按钮视图：点击原地更新 Mark 实时价格卡片，不刷屏聊天室。"""

        def __init__(self, bot_ref: "RadarBotClient"):
            super().__init__(timeout=None)
            self.bot_ref = bot_ref
            self._last_click_by_user: Dict[int, float] = {}

        @discord.ui.button(
            label="一键刷新最新价",
            emoji="🔄",
            style=discord.ButtonStyle.primary,
            custom_id="mark_live_refresh_v1",
        )
        async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
            import time as _t
            uid = getattr(interaction.user, "id", 0)
            now_t = _t.monotonic()
            prev_t = self._last_click_by_user.get(uid, 0.0)
            if (now_t - prev_t) < BOT_COOLDOWN_SECONDS:
                wait_s = BOT_COOLDOWN_SECONDS - (now_t - prev_t)
                await interaction.response.send_message(
                    f"⏳ 刷新太快啦，请 **{wait_s:.1f} 秒** 后再点。", ephemeral=True
                )
                return
            self._last_click_by_user[uid] = now_t
            await interaction.response.defer()
            emb_dict = await asyncio.to_thread(
                build_mark_embed_dict,
                self.bot_ref.mark_watch_path,
                self.bot_ref.live_quotes_path,
                None,
                self.bot_ref.snapshot_path,
            )
            await interaction.edit_original_response(embed=_embed_from_dict(emb_dict), view=self)

    class RadarBotClient(discord.Client):
        """独立 Discord 双向斜杠交互客户端（物理隔离于主雷达守护进程）。"""

        def __init__(
            self,
            guild_id: str = "",
            snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
            ledger_path: str = DEFAULT_LEDGER_PATH,
            copy_ledger_path: str = DEFAULT_COPY_LEDGER_PATH,
            kol_ledger_path: str = DEFAULT_KOL_COPY_LEDGER_PATH,
            mark_watch_path: str = DEFAULT_MARK_WATCH_PATH,
            live_quotes_path: str = DEFAULT_LIVE_QUOTES_PATH,
            public_guild_ids: Optional[Sequence[str]] = None,
        ):
            intents = discord.Intents.default()
            super().__init__(intents=intents)
            self.guild_id = str(guild_id or "").strip()
            self.public_guild_ids: List[str] = [
                gid for gid in parse_guild_id_list(",".join(str(x) for x in (public_guild_ids or [])))
                if gid != self.guild_id
            ]
            self.snapshot_path = snapshot_path
            self.ledger_path = ledger_path
            self.copy_ledger_path = copy_ledger_path
            self.kol_ledger_path = kol_ledger_path
            self.mark_watch_path = mark_watch_path
            self.live_quotes_path = live_quotes_path
            self.tree = app_commands.CommandTree(self)
            self.synced_mode = "NONE"
            self.synced_count = 0
            self._register_commands()

        def _is_primary_guild_interaction(self, interaction: discord.Interaction) -> bool:
            if not self.guild_id.isdigit():
                return True
            igid = getattr(interaction, "guild_id", None)
            if igid is None:
                return False
            return str(igid) == self.guild_id

        def _register_commands(self) -> None:
            bot_ref = self

            @self.tree.command(name="check", description="直连 ZenoView 新看盘：秒查美股 + 5000+ A股 + 加密货币现货信号、撑压与体检")
            @app_commands.describe(ticker="输入美股(NVDA/SOXL)、A股(600519/茅台/588200)或加密货币(BTC-USD/SOL/比特币)")
            @app_commands.checks.cooldown(1, CHECK_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def check_cmd(interaction: discord.Interaction, ticker: str):
                await interaction.response.defer(thinking=True)
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                if discord_zenoview_bridge is not None:
                    st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                    emb_dict = await asyncio.to_thread(
                        discord_zenoview_bridge.build_zenoview_check_embed_dict,
                        ticker,
                        st,
                        snap,
                        None,
                        discord_zenoview_bridge.DEFAULT_API_BASE,
                        cache_root,
                    )
                else:
                    lq = _load_live_quotes_safe(bot_ref.live_quotes_path)
                    emb_dict = build_check_embed_dict(ticker, snap, live_quotes=lq)
                await interaction.followup.send(embed=_embed_from_dict(emb_dict))

            @check_cmd.autocomplete("ticker")
            async def check_autocomplete(interaction: discord.Interaction, current: str):
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                if discord_zenoview_bridge is not None:
                    cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                    st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                    choices = discord_zenoview_bridge.build_zenoview_autocomplete_choices(
                        current, store=st, snapshot=snap, limit=25
                    )
                else:
                    choices = build_autocomplete_choices(current, snap, limit=25)
                return [app_commands.Choice(name=label, value=val) for label, val in choices]

            @self.tree.command(name="vix", description="今天大盘安全吗？看恐慌温度、抄底灯亮了没和场外资金风向")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def vix_cmd(interaction: discord.Interaction):
                await interaction.response.defer()
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                if discord_zenoview_bridge is not None:
                    cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                    st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                    mp = await asyncio.to_thread(discord_zenoview_bridge.fetch_zenoview_macro_pulse)
                    ov = st.get_market_overview()
                    snap = discord_zenoview_bridge.merge_macro_pulse_into_snapshot(snap, mp, ov)
                emb_dict = build_vix_embed_dict(snap)
                reg = snap.get("zenoview_regime") if isinstance(snap, dict) else None
                if isinstance(reg, dict) and reg.get("score") is not None:
                    emb_dict["description"] = (
                        f"{emb_dict.get('description', '')}\n"
                        f"🎯 **ZenoView 市场态度**：**{reg.get('score')}/100**（{reg.get('status_label') or ''}）｜ 📊 {discord_zenoview_bridge.DEFAULT_WEB_URL}"
                    )
                await interaction.followup.send(embed=_embed_from_dict(emb_dict))

            @self.tree.command(name="def", description="一键查看防御因子动态撑压、拐头状态与全市场普跌预警")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def def_cmd(interaction: discord.Interaction):
                await interaction.response.defer()
                emb_dict = await asyncio.to_thread(build_def_embed_dict, None, bot_ref.snapshot_path)
                await interaction.followup.send(embed=_embed_from_dict(emb_dict))

            @self.tree.command(name="top5", description="ZenoView 新看盘强势领涨 Top 5（支持美股 / A股 / AI硬科技红黑榜）")
            @app_commands.describe(market="选择市场榜单：默认美股，可选 A股 或 AI硬科技红黑榜")
            @app_commands.choices(
                market=[
                    app_commands.Choice(name="美股 (US)", value="US"),
                    app_commands.Choice(name="A股 (CN)", value="CN"),
                    app_commands.Choice(name="AI硬科技红黑榜 (最强5+最弱5)", value="TECH"),
                ]
            )
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def top5_cmd(interaction: discord.Interaction, market: Optional[app_commands.Choice[str]] = None):
                await interaction.response.defer(thinking=True)
                mkt_val = market.value if market is not None else "US"
                if discord_zenoview_bridge is not None:
                    cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                    st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                    if mkt_val == "TECH":
                        snap = load_radar_snapshot(bot_ref.snapshot_path)
                        emb_dict = await asyncio.to_thread(
                            discord_zenoview_bridge.build_zenoview_tech_rank_embed_dict,
                            st,
                            cache_root,
                            snap,
                        )
                        await interaction.followup.send(embed=_embed_from_dict(emb_dict))
                        return
                    emb_dict = await asyncio.to_thread(
                        discord_zenoview_bridge.build_zenoview_top5_embed_dict,
                        mkt_val,
                        st,
                        cache_root,
                    )
                    if "尚未就绪" not in str(emb_dict.get("description") or ""):
                        await interaction.followup.send(embed=_embed_from_dict(emb_dict))
                        return
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                await interaction.followup.send(embed=_embed_from_dict(build_top5_embed_dict(snap)))

            @self.tree.command(name="tech5", description="AI硬科技红黑榜：存储/半导体CPU/光通信/设备/太空/BE·VST电力/算力云 最强5 vs 最弱5")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def tech5_cmd(interaction: discord.Interaction):
                await interaction.response.defer(thinking=True)
                if discord_zenoview_bridge is None:
                    await interaction.followup.send("❌ 硬科技榜单模块暂未加载。", ephemeral=True)
                    return
                cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                emb_dict = await asyncio.to_thread(
                    discord_zenoview_bridge.build_zenoview_tech_rank_embed_dict,
                    st,
                    cache_root,
                    snap,
                )
                await interaction.followup.send(embed=_embed_from_dict(emb_dict))

            @self.tree.command(name="ledger", description="最近 30 天群里发的提醒准不准？（做多与防接刀分开算账）")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def ledger_cmd(interaction: discord.Interaction):
                if not bot_ref._is_primary_guild_interaction(interaction):
                    await interaction.response.send_message(PRIVATE_GUILD_DENY_MSG, ephemeral=True)
                    return
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                emb = _embed_from_dict(build_ledger_embed_dict(ledger_path=bot_ref.ledger_path, snapshot=snap))
                await interaction.response.send_message(embed=emb)

            @self.tree.command(name="temp", description="看纳指/标普期货先导、大盘与日内泡沫评分和抄底指数（不含BTC）")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def temp_cmd(interaction: discord.Interaction):
                await interaction.response.defer()
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                if discord_zenoview_bridge is not None:
                    cache_root = os.path.dirname(os.path.abspath(bot_ref.snapshot_path))
                    st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                    mp = await asyncio.to_thread(discord_zenoview_bridge.fetch_zenoview_macro_pulse)
                    ov = st.get_market_overview()
                    snap = discord_zenoview_bridge.merge_macro_pulse_into_snapshot(snap, mp, ov)
                emb_dict = build_temp_embed_dict(snap)
                if discord_zenoview_bridge is not None:
                    emb_dict["description"] = (
                        f"{emb_dict.get('description', '')}\n📊 ZenoView 新看盘：{discord_zenoview_bridge.DEFAULT_WEB_URL}"
                    )
                await interaction.followup.send(embed=_embed_from_dict(emb_dict))

            @self.tree.command(name="copy", description="对比查看 $1,000 双轨模拟跟单账本（V5.4稳健 vs V5.5激进KOL狙击）")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def copy_cmd(interaction: discord.Interaction):
                if not bot_ref._is_primary_guild_interaction(interaction):
                    await interaction.response.send_message(PRIVATE_GUILD_DENY_MSG, ephemeral=True)
                    return
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                emb = _embed_from_dict(
                    build_copy_embed_dict(
                        copy_ledger_path=bot_ref.copy_ledger_path,
                        kol_ledger_path=bot_ref.kol_ledger_path,
                        snapshot=snap,
                    )
                )
                await interaction.response.send_message(embed=emb)

            @self.tree.command(name="mark", description="一键查看并实时刷新 Mark 今日正T 点位最新价格与距买点距离")
            @app_commands.checks.cooldown(1, BOT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def mark_cmd(interaction: discord.Interaction):
                await interaction.response.defer()
                emb_dict = await asyncio.to_thread(
                    build_mark_embed_dict,
                    bot_ref.mark_watch_path,
                    bot_ref.live_quotes_path,
                    None,
                    bot_ref.snapshot_path,
                )
                await interaction.followup.send(embed=_embed_from_dict(emb_dict), view=MarkRefreshView(bot_ref))

            @self.tree.command(name="ai", description="管理员私有：AI 首席策略师大白话盘中剧本（大盘/QQQ/SPY·VOO/SOXX）")
            @app_commands.describe(
                target="选择解盘视角（大盘全景 / QQQ / SPY·VOO / SOXX）",
                engine="选择大模型引擎（默认自动：Gemini 优先 + DeepSeek 兜底）",
                refresh="True=实时调用大模型并更新缓存 / False=秒读最新缓存",
                private="True=仅自己可见 / False=发送到当前频道",
            )
            @app_commands.choices(
                target=[
                    app_commands.Choice(name="大盘全景", value="OVERVIEW"),
                    app_commands.Choice(name="QQQ", value="QQQ"),
                    app_commands.Choice(name="SPY / VOO", value="SPY"),
                    app_commands.Choice(name="SOXX", value="SOXX"),
                    app_commands.Choice(name="KOSPI (韩国综指)", value="KOSPI"),
                ],
                engine=[
                    app_commands.Choice(name="自动(Gemini优先)", value="auto"),
                    app_commands.Choice(name="强制Gemini", value="gemini"),
                    app_commands.Choice(name="强制DeepSeek", value="deepseek"),
                ],
            )
            @app_commands.checks.cooldown(1, AI_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def ai_cmd(
                interaction: discord.Interaction,
                target: str = "OVERVIEW",
                engine: str = "auto",
                refresh: bool = True,
                private: bool = True,
            ):
                if not bot_ref._is_primary_guild_interaction(interaction):
                    await interaction.response.send_message(PRIVATE_GUILD_DENY_MSG, ephemeral=True)
                    return
                if ai_commentary_engine is None or not ai_commentary_engine.is_discord_owner(interaction.user.id):
                    await interaction.response.send_message(AI_OWNER_DENY_MSG, ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=private)
                snap = load_radar_snapshot(bot_ref.snapshot_path)
                resp = await asyncio.to_thread(
                    handle_ai_command_request,
                    interaction.user.id,
                    target,
                    engine,
                    refresh,
                    snap,
                )
                if not resp.get("allowed"):
                    await interaction.followup.send(resp.get("message") or AI_OWNER_DENY_MSG, ephemeral=True)
                    return
                emb = _embed_from_dict(resp["embed"])
                await interaction.followup.send(embed=emb, ephemeral=private)

            @self.tree.command(name="aichat", description="DeepSeek 深度思考 + 实时联网问答：任何问题都能聊（默认全群可见）")
            @app_commands.describe(
                question="你想问的问题（任何话题都可以，最多 800 字）",
                private="False=公开回复到当前频道（默认）/ True=仅自己可见",
            )
            @app_commands.checks.cooldown(1, AICHAT_COOLDOWN_SECONDS, key=lambda i: i.user.id)
            async def aichat_cmd(
                interaction: discord.Interaction,
                question: str,
                private: bool = False,
            ):
                await interaction.response.defer(ephemeral=private)
                asker_name = getattr(interaction.user, "display_name", None) or getattr(interaction.user, "name", "")
                resp = await asyncio.to_thread(
                    handle_aichat_command_request,
                    question,
                    requester_name=str(asker_name or ""),
                )
                emb = _embed_from_dict(resp["embed"])
                await interaction.followup.send(embed=emb, ephemeral=private)

            @self.tree.command(name="resonance", description="日K×分钟级撑压共振雷达：查看监控池、增删标的、一键静音与干跑检测")
            @app_commands.describe(
                action="操作类型：查看状态 / 添加标的 / 移除标的 / 静音 / 干跑体检",
                symbol="股票代码（如 MU、SOXL、SKHYNIX；add/remove 时必填）",
                mode="监控时段：美股日盘(rth) / 24H含夜盘(24h)",
                minutes="静音分钟数（mute 时填，0=立即解除静音）",
            )
            @app_commands.choices(
                action=[
                    app_commands.Choice(name="查看状态 (status)", value="status"),
                    app_commands.Choice(name="添加标的 (add)", value="add"),
                    app_commands.Choice(name="移除标的 (remove)", value="remove"),
                    app_commands.Choice(name="一键静音/恢复 (mute)", value="mute"),
                    app_commands.Choice(name="立即干跑检测 (scan)", value="scan"),
                ],
                mode=[
                    app_commands.Choice(name="美股日盘+盘前 (rth)", value="rth"),
                    app_commands.Choice(name="夜盘+全天 24H (24h)", value="24h"),
                ],
            )
            async def resonance_cmd(
                interaction: discord.Interaction,
                action: str = "status",
                symbol: str = "",
                mode: str = "rth",
                minutes: int = 120,
            ):
                if not bot_ref._is_primary_guild_interaction(interaction):
                    await interaction.response.send_message(PRIVATE_GUILD_DENY_MSG, ephemeral=True)
                    return
                try:
                    import zenoview_resonance_monitor as zrm
                except Exception as exc:
                    await interaction.response.send_message(f"❌ 共振模块加载失败: {exc}", ephemeral=True)
                    return

                engine_res = getattr(bot_ref, "resonance_engine", None) or zrm.ResonanceMonitorEngine()
                cfg = engine_res.get_config()

                is_owner = bool(
                    (ai_commentary_engine is not None and ai_commentary_engine.is_discord_owner(interaction.user.id))
                    or getattr(getattr(interaction.user, "guild_permissions", None), "administrator", False)
                )

                if action in ("add", "remove", "mute", "scan") and not is_owner:
                    await interaction.response.send_message("🔒 仅群主/管理员可修改共振雷达配置。", ephemeral=True)
                    return

                if action == "status":
                    mute_until = float(cfg.get("mute_until_ts") or 0.0)
                    now_ts = time.time()
                    mute_txt = f"静音中（还剩 {int((mute_until - now_ts) / 60) + 1} 分钟）" if mute_until > now_ts else "运行中 ✅"
                    ch_txt = "、".join(f"<#{cid}>" for cid in cfg.get("target_channel_ids", []))
                    today_key = zrm._et_date_str()
                    today_cnt = (engine_res.state.get("daily_counts") or {}).get(today_key) or {}
                    cnt_txt = ", ".join(f"{k}:{v}" for k, v in today_cnt.items()) if today_cnt else "今日 0 条"
                    emb = discord.Embed(
                        title="⚡ ZenoView 日K × 分钟级撑压共振雷达",
                        color=0x10B981,
                        description=(
                            f"**状态**：{mute_txt}\n"
                            f"**推送频道**：{ch_txt}\n"
                            f"**美股盘前+正盘池 (08:00–16:00 ET)**：`{', '.join(cfg.get('rth_symbols', [])) or '--'}`\n"
                            f"**夜盘+全天 24H 池**：`{', '.join(cfg.get('always_on_symbols', [])) or '--'}`\n"
                            f"**防刷屏护栏**：差 `≤{cfg.get('tol_pct')}%` · 贴近 `≤{cfg.get('near_price_pct')}%` · "
                            f"单票4h冷却/日限{cfg.get('max_alerts_per_symbol_per_day')}条 · 15m同波合并\n"
                            f"**今日已触发**：`{cnt_txt}`"
                        ),
                    )
                    await interaction.response.send_message(embed=emb, ephemeral=True)
                    return

                if action == "add":
                    sym_u = str(symbol or "").strip().upper()
                    if sym_u in ("SKHY", "SK海力士", "海力士"):
                        sym_u = "SKHYNIX"
                    if not sym_u or not zrm.SYMBOL_RE.match(sym_u):
                        await interaction.response.send_message("❌ 请输入有效股票代码（如 `MU`、`SOXL`、`SKHYNIX`）。", ephemeral=True)
                        return
                    rth_list = [s for s in cfg.get("rth_symbols", []) if s != sym_u]
                    always_list = [s for s in cfg.get("always_on_symbols", []) if s != sym_u]
                    if mode == "24h":
                        always_list.append(sym_u)
                    else:
                        rth_list.append(sym_u)
                    cfg["rth_symbols"] = rth_list
                    cfg["always_on_symbols"] = always_list
                    engine_res.update_config(cfg)
                    pool_cn = "夜盘+全天 24H 池" if mode == "24h" else "美股日盘池"
                    await interaction.response.send_message(f"✅ 已将 `{sym_u}` 加入 **{pool_cn}**。", ephemeral=True)
                    return

                if action == "remove":
                    sym_u = str(symbol or "").strip().upper()
                    if sym_u in ("SKHY", "SK海力士", "海力士"):
                        sym_u = "SKHYNIX"
                    before = set(cfg.get("rth_symbols", [])) | set(cfg.get("always_on_symbols", []))
                    if sym_u not in before:
                        await interaction.response.send_message(f"⚠️ `{sym_u}` 当前不在监控池中。", ephemeral=True)
                        return
                    cfg["rth_symbols"] = [s for s in cfg.get("rth_symbols", []) if s != sym_u]
                    cfg["always_on_symbols"] = [s for s in cfg.get("always_on_symbols", []) if s != sym_u]
                    engine_res.update_config(cfg)
                    await interaction.response.send_message(f"✅ 已从共振监控池移除 `{sym_u}`。", ephemeral=True)
                    return

                if action == "mute":
                    mins = max(0, min(1440, int(minutes)))
                    cfg["mute_until_ts"] = (time.time() + mins * 60.0) if mins > 0 else 0.0
                    engine_res.update_config(cfg)
                    if mins == 0:
                        await interaction.response.send_message("🔔 已解除静音，日分共振雷达恢复推送。", ephemeral=True)
                    else:
                        await interaction.response.send_message(f"🔕 已静音 **{mins} 分钟**（期间不推任何共振卡）。", ephemeral=True)
                    return

                if action == "scan":
                    await interaction.response.defer(ephemeral=True)
                    _, results = await asyncio.to_thread(engine_res.scan_once, dry_run=True)
                    lines = []
                    for r in results:
                        sym_r = r.get("symbol")
                        px = r.get("price")
                        confs = r.get("confluences") or []
                        if not r.get("ok"):
                            lines.append(f"• `{sym_r}`：暂缺日K/分时数据")
                        elif not confs:
                            lines.append(f"• `{sym_r}` (`{px}`)：暂无日/分重合（差 > {cfg.get('tol_pct')}%）")
                        else:
                            for cf in confs:
                                side_cn = "🟢支撑" if cf.get("side") == "support" else "🔴压力"
                                near_tag = "🔥已贴近" if cf.get("price_in_or_near") else f"距 {cf.get('price_dist_pct')}%"
                                lines.append(
                                    f"• `{sym_r}` (`{px}`) {side_cn} {cf.get('daily_key')}≈{cf.get('tf')}{cf.get('intraday_key')} "
                                    f"`{cf.get('zone')}` (差{cf.get('diff_pct')}%, {near_tag})"
                                )
                    emb = discord.Embed(
                        title="🔍 日K × 分钟级共振干跑体检（不发群）",
                        description="\n".join(lines) if lines else "无数据",
                        color=0x38BDF8,
                    )
                    await interaction.followup.send(embed=emb, ephemeral=True)
                    return

            @self.tree.command(
                name="brief",
                description="查看今日《ZenoView 盘前作战图》（核心9标多空猎杀区、止损与日分共振）",
            )
            @app_commands.describe(
                refresh="是否强制实时刷新（默认使用10分钟缓存）",
                private="仅自己可见（默认公开展示到当前频道）",
            )
            async def brief_cmd(
                interaction: discord.Interaction,
                refresh: bool = False,
                private: bool = False,
            ):
                if not bot_ref._is_primary_guild_interaction(interaction):
                    await interaction.response.send_message(PRIVATE_GUILD_DENY_MSG, ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=private)
                try:
                    import zenoview_premarket_brief as zpb

                    def _load_brief() -> Dict[str, Any]:
                        url = "http://127.0.0.1:8789/api/premarket_brief" + ("?refresh=1" if refresh else "")
                        req = urllib.request.Request(url, headers={"Accept": "application/json"})
                        try:
                            with urllib.request.urlopen(req, timeout=20) as resp:
                                if int(getattr(resp, "status", 200)) == 200:
                                    return json.loads(resp.read().decode("utf-8"))
                        except Exception:
                            pass
                        return zpb.build_premarket_brief()

                    brief_doc = await asyncio.to_thread(_load_brief)
                    emb = _embed_from_dict(zpb.format_premarket_brief_discord_embed(brief_doc))
                    await interaction.followup.send(embed=emb, ephemeral=private)
                except Exception as exc:
                    await interaction.followup.send(f"❌ 生成盘前作战图失败: {exc}", ephemeral=True)

            @self.tree.error
            async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
                if isinstance(error, app_commands.CommandOnCooldown):
                    msg = f"⏳ 查询太快啦，请 **{error.retry_after:.1f} 秒** 后再试（防刷屏冷却保护）。"
                    try:
                        if interaction.response.is_done():
                            await interaction.followup.send(msg, ephemeral=True)
                        else:
                            await interaction.response.send_message(msg, ephemeral=True)
                    except Exception:
                        pass
                    return
                print(f"[!] ⚠️ Slash 命令执行异常: {error}")
                try:
                    err_msg = "❌ 查询处理出现临时异常，请稍后重试。"
                    if interaction.response.is_done():
                        await interaction.followup.send(err_msg, ephemeral=True)
                    else:
                        await interaction.response.send_message(err_msg, ephemeral=True)
                except Exception:
                    pass

        def apply_public_guild_scope(self, pub_guild_id: str) -> "discord.Object":
            pub_obj = discord.Object(id=int(pub_guild_id))
            self.tree.copy_global_to(guild=pub_obj)
            for priv_name in PRIVATE_ONLY_COMMANDS:
                self.tree.remove_command(priv_name, guild=pub_obj)
            return pub_obj

        async def setup_hook(self) -> None:
            # 后台预热 ZenoView 静态榜单与 5,000+ A股检索索引（零阻塞斜杠同步）
            if discord_zenoview_bridge is not None:
                cache_root = os.path.dirname(os.path.abspath(self.snapshot_path))
                st = discord_zenoview_bridge.get_static_store(cache_dir=cache_root)
                asyncio.create_task(asyncio.to_thread(st.ensure_static_files, False))
            # 注册持久化刷新按钮视图，机器人重启后历史 /mark 卡片上的“一键刷新”按钮仍可直接使用
            self.add_view(MarkRefreshView(self))
            if self.guild_id.isdigit():
                try:
                    guild_obj = discord.Object(id=int(self.guild_id))
                    self.tree.copy_global_to(guild=guild_obj)
                    synced = await self.tree.sync(guild=guild_obj)
                    self.synced_mode = f"GUILD:{self.guild_id}"
                    self.synced_count = len(synced)
                    print(f"[+] ✅ 已向 Guild ({self.guild_id}) 瞬时同步 {len(synced)} 个斜杠命令: {[c.name for c in synced]}")
                    for pub_gid in self.public_guild_ids:
                        try:
                            pub_obj = self.apply_public_guild_scope(pub_gid)
                            pub_synced = await self.tree.sync(guild=pub_obj)
                            print(f"[+] ✅ 已向公开群 ({pub_gid}) 同步 {len(pub_synced)} 个隔离斜杠命令: {[c.name for c in pub_synced]}")
                        except Exception as pub_exc:
                            print(f"[!] ⚠️ 公开群 ({pub_gid}) 命令同步失败: {pub_exc}")
                    return
                except Exception as exc:
                    print(f"[!] ⚠️ Guild ({self.guild_id}) 同步失败，回退全局同步: {exc}")
            for pub_gid in self.public_guild_ids:
                try:
                    pub_obj = self.apply_public_guild_scope(pub_gid)
                    pub_synced = await self.tree.sync(guild=pub_obj)
                    print(f"[+] ✅ 已向公开群 ({pub_gid}) 同步 {len(pub_synced)} 个隔离斜杠命令: {[c.name for c in pub_synced]}")
                except Exception as pub_exc:
                    print(f"[!] ⚠️ 公开群 ({pub_gid}) 命令同步失败: {pub_exc}")
            synced = await self.tree.sync()
            self.synced_mode = "GLOBAL"
            self.synced_count = len(synced)
            print(f"[+] ✅ 已全局同步 {len(synced)} 个斜杠命令: {[c.name for c in synced]}")

        async def _resonance_monitor_loop(self) -> None:
            await self.wait_until_ready()
            await asyncio.sleep(20)
            try:
                import zenoview_resonance_monitor as zrm
            except Exception as exc:
                print(f"[!] ⚠️ 日分共振雷达模块加载失败: {exc}")
                return

            if getattr(self, "resonance_engine", None) is None:
                self.resonance_engine = zrm.ResonanceMonitorEngine()
            print("[+] ⚡ ZenoView 日K×分钟级共振后台监控已启动（5 层防刷屏）")

            while not self.is_closed():
                interval_sec = 120
                try:
                    cfg = self.resonance_engine.get_config()
                    interval_sec = max(60, min(600, int(cfg.get("scan_interval_sec") or 120)))
                    events, _ = await asyncio.to_thread(self.resonance_engine.scan_once, dry_run=False)
                    if events:
                        emb_dict = zrm.format_resonance_discord_embed_dict(events)
                        emb = _embed_from_dict(emb_dict)
                        target_ids = cfg.get("target_channel_ids") or zrm.DEFAULT_TARGET_CHANNEL_IDS
                        sent_cnt = 0
                        for cid in target_ids:
                            try:
                                ch = self.get_channel(int(cid))
                                if ch is None:
                                    ch = await self.fetch_channel(int(cid))
                                if ch is not None and hasattr(ch, "send"):
                                    await ch.send(embed=emb)
                                    sent_cnt += 1
                            except Exception as send_exc:
                                print(f"[!] ⚠️ 共振卡发送到频道 {cid} 失败: {send_exc}")
                        print(f"[+] ⚡ 已推送日分共振卡 ({len(events)} 标的 -> {sent_cnt}/{len(target_ids)} 频道)")
                except Exception as loop_exc:
                    print(f"[!] ⚠️ 日分共振巡检异常: {loop_exc}")

                # 每日美东 08:30（周一至周五）定时推送《ZenoView 盘前作战图》到 #豆泥量化策略
                try:
                    import zenoview_premarket_brief as zpb

                    should_send, et_day = zpb.should_send_scheduled_brief()
                    if should_send:
                        def _fetch_scheduled_brief() -> Dict[str, Any]:
                            url = "http://127.0.0.1:8789/api/premarket_brief?refresh=1"
                            req = urllib.request.Request(url, headers={"Accept": "application/json"})
                            try:
                                with urllib.request.urlopen(req, timeout=25) as resp:
                                    if int(getattr(resp, "status", 200)) == 200:
                                        return json.loads(resp.read().decode("utf-8"))
                            except Exception:
                                pass
                            return zpb.build_premarket_brief()

                        brief_doc = await asyncio.to_thread(_fetch_scheduled_brief)
                        emb_brief = _embed_from_dict(zpb.format_premarket_brief_discord_embed(brief_doc))
                        ch_brief = self.get_channel(int(zpb.DEFAULT_BRIEF_CHANNEL_ID))
                        if ch_brief is None:
                            ch_brief = await self.fetch_channel(int(zpb.DEFAULT_BRIEF_CHANNEL_ID))
                        if ch_brief is not None and hasattr(ch_brief, "send"):
                            await ch_brief.send(embed=emb_brief)
                            zpb.mark_scheduled_brief_sent(et_day)
                            print(f"[+] 🗺️ 已自动推送 {et_day} 《ZenoView 盘前作战图》 -> 频道 {zpb.DEFAULT_BRIEF_CHANNEL_ID}")
                except Exception as brief_exc:
                    print(f"[!] ⚠️ 盘前作战图定时检查异常: {brief_exc}")

                await asyncio.sleep(interval_sec)

        async def on_ready(self) -> None:
            user_str = str(self.user) if self.user else "Unknown"
            user_id = getattr(self.user, "id", "--")
            print(
                f"[+] 🤖 Discord 交互机器人已上线: {user_str} (ID: {user_id}) | "
                f"命令同步: {self.synced_mode} ({self.synced_count} 个) | 只读快照: {self.snapshot_path}"
            )
            if getattr(self, "_resonance_task", None) is None or self._resonance_task.done():
                self._resonance_task = asyncio.create_task(self._resonance_monitor_loop())


def main(
    env_path: Optional[str] = None,
    env_override: Optional[Dict[str, str]] = None,
    snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
    ledger_path: str = DEFAULT_LEDGER_PATH,
) -> int:
    """独立进程入口：未配置 DISCORD_BOT_TOKEN 时打印指引并优雅返回 0，绝不抛出未捕获异常。"""
    if env_override is None:
        load_env_values(env_path)
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        guild_id = os.environ.get("DISCORD_GUILD_ID", "").strip()
        pub_guilds_raw = os.environ.get("DISCORD_PUBLIC_GUILD_IDS", "").strip()
    else:
        token = str(env_override.get("DISCORD_BOT_TOKEN", "")).strip()
        guild_id = str(env_override.get("DISCORD_GUILD_ID", "")).strip()
        pub_guilds_raw = str(env_override.get("DISCORD_PUBLIC_GUILD_IDS", "")).strip()

    if not token:
        print("=" * 68)
        print("[*] ℹ️ 未检测到 DISCORD_BOT_TOKEN，Discord 双向交互机器人优雅退出 (exit 0)。")
        print("    请在项目根目录 .env 中添加：")
        print("      DISCORD_BOT_TOKEN=<你的 Discord Bot Token>")
        print("      DISCORD_GUILD_ID=<可选：服务器 Guild ID，配置后命令秒级生效>")
        print("    配置完成后运行 start_discord_bot.bat 或 python -u discord_radar_bot.py 即可独立上线。")
        print("=" * 68)
        return 0

    if not _DISCORD_PY_AVAILABLE:
        print("[!] ❌ 当前 Python 环境未安装 discord.py，请先执行: python -m pip install -U discord.py")
        return 1

    print(f"[*] 🚀 启动独立 Discord 双向交互机器人 (零行情 API 调用 · 只读快照={snapshot_path}) ...")
    client = RadarBotClient(
        guild_id=guild_id,
        snapshot_path=snapshot_path,
        ledger_path=ledger_path,
        public_guild_ids=parse_guild_id_list(pub_guilds_raw),
    )
    try:
        client.run(token, log_handler=None)
    except discord.LoginFailure:
        print("[!] ❌ Discord Bot Token 鉴权失败，请检查 .env 中的 DISCORD_BOT_TOKEN 是否有效或是否已重置。")
        return 1
    except KeyboardInterrupt:
        print("[*] Discord 交互机器人已收到中断信号，优雅退出。")
        return 0
    except Exception as exc:
        print(f"[!] ❌ Discord 交互机器人运行异常退出: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
