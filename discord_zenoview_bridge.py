# -*- coding: utf-8 -*-
"""
Discord Bot <-> ZenoView 8789 只读服务桥梁 (discord_zenoview_bridge.py)

职责与安全红线：
1. 优先直连迪拜本机 `http://127.0.0.1:8789` 回环只读 API（永久免鉴权、零外部 API 配额压力），
   复用 `/api/chart`、`/api/options_wall`、`/api/ai_prediction`、`/api/macro_pulse` 与 `/api/cn_quotes`。
2. 内置只读静态池缓存（`universe_screener.json`、`market_overview.json`、`cn_screener.json`、`cn_symbol_directory.json`），
   支持数千只美股（711 核心 + 池外按需）+ 7,201 只全市场 A 股（6位代码/中文名/拼音首字母）+ 韩股/亚太指数查询与补全。
3. 严格防超时（总预算 22.0s，含冷拉重试与本地磁盘缓存兜底）与防打爆 1G 内存（本机并发锁 Semaphore(2)，遇 503 友好退让提示），零触碰任何账本或主雷达源码。
"""

from __future__ import annotations

import json
import math
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
DEFAULT_STATIC_SUBDIR = "zenoview_static"
DEFAULT_API_BASE = "http://127.0.0.1:8789"
DEFAULT_WEB_URL = "https://zenoview.app"
DEFAULT_REMOTE_DATA_BASE = "https://zenoview.app/data"
DEFAULT_CHECK_TIMEOUT_SEC = 22.0
STATIC_SYNC_TTL_SEC = 6 * 3600.0
MACRO_MEM_TTL_SEC = 10.0

_US_TICKER_RE = re.compile(r"^[A-Z]{1,5}([.-][A-Z]{1,2})?$")
_CN_CANON_RE = re.compile(r"^(\d{6})\.(SS|SZ|BJ)$")
_CN_CODE_INPUT_RE = re.compile(r"^(?:(SH|SZ|BJ))?(\d{6})(?:\.(SS|SZ|BJ))?$")
_CN_ETF_PREFIXES = ("51", "56", "58", "15", "16", "18", "50", "52")
_CN_INDEX_CODES = frozenset({"000300", "000001", "000688", "399001", "399006"})
_CRYPTO_CANON_RE = re.compile(r"^([A-Z0-9]{2,10})-USD$")
_CRYPTO_USDT_RE = re.compile(r"^([A-Z0-9]{2,10})USDT$")
_CRYPTO_SLASH_RE = re.compile(r"^([A-Z0-9]{2,10})/(?:USDT|USD)$")
_CRYPTO_RESERVED_TRADFI = frozenset({"SAMSUNG", "SKHYNIX"})
_CRYPTO_BLOCKED_BASES = frozenset({"USD", "USDT", "USDC", "BUSD", "FDUSD", "TUSD", "USDP"})

_CRYPTO_SPECS: Dict[str, str] = {
    "BTC-USD": "比特币 (BTC)",
    "ETH-USD": "以太坊 (ETH)",
    "BNB-USD": "币安币 (BNB)",
    "SOL-USD": "索拉纳 (SOL)",
    "ZEC-USD": "大零币 (ZEC)",
    "XRP-USD": "瑞波币 (XRP)",
    "DOGE-USD": "狗狗币 (DOGE)",
    "SUI-USD": "Sui (SUI)",
    "LINK-USD": "Chainlink (LINK)",
    "AVAX-USD": "雪崩 (AVAX)",
    "ADA-USD": "艾达币 (ADA)",
    "LTC-USD": "莱特币 (LTC)",
    "AAVE-USD": "Aave (AAVE)",
    "UNI-USD": "Uniswap (UNI)",
    "TON-USD": "Toncoin (TON)",
    "DOT-USD": "Polkadot (DOT)",
    "NEAR-USD": "Near (NEAR)",
    "ARB-USD": "Arbitrum (ARB)",
    "OP-USD": "Optimism (OP)",
    "APT-USD": "Aptos (APT)",
}
_CRYPTO_COLLISION_ETFS: Dict[str, str] = {
    "BTC": "Grayscale Bitcoin Mini Trust (美股 ETF)",
    "ETH": "Grayscale Ethereum Mini Trust (美股 ETF)",
}

_APAC_SPECS: Dict[str, Dict[str, Any]] = {
    "SAMSUNG": {"name": "三星电子", "market": "KR_PERP", "currency": "USD", "decimals": 2, "cat": "韩国芯片 · 24H永续"},
    "SKHYNIX": {"name": "SK海力士", "market": "KR_PERP", "currency": "USD", "decimals": 2, "cat": "韩国芯片 · 24H永续"},
    "^KS11": {"name": "韩国综指", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "^N225": {"name": "日经225", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "^TWII": {"name": "台湾加权", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "^HSI": {"name": "恒生指数", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "HSTECH": {"name": "恒生科技", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "000688": {"name": "科创50", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
    "399006": {"name": "创业板指", "market": "APAC_INDEX", "currency": "PT", "decimals": 2, "cat": "亚太指数"},
}

ZENOVIEW_ALIASES: Dict[str, List[str]] = {
    # 美股龙头与大盘 ETF
    "英伟达": ["NVDA"], "老黄": ["NVDA"], "nvda": ["NVDA"],
    "特斯拉": ["TSLA"], "tsla": ["TSLA"],
    "苹果": ["AAPL"], "aapl": ["AAPL"],
    "微软": ["MSFT"], "msft": ["MSFT"],
    "谷歌": ["GOOGL"], "goog": ["GOOGL"], "googl": ["GOOGL"],
    "亚马逊": ["AMZN"], "amzn": ["AMZN"],
    "脸书": ["META"], "meta": ["META"],
    "博通": ["AVGO"], "avgo": ["AVGO"],
    "超微": ["AMD"], "amd": ["AMD"],
    "美光": ["MU"], "mu": ["MU"],
    "台积电": ["TSM"], "tsm": ["TSM"],
    "英特尔": ["INTC"], "intc": ["INTC"],
    "阿斯麦": ["ASML"], "asml": ["ASML"],
    "帕兰提尔": ["PLTR"], "pltr": ["PLTR"],
    "艾尔测试": ["AEHR"], "aehr": ["AEHR"],
    "康宁": ["GLW"], "glw": ["GLW"],
    "可口可乐": ["KO"], "ko": ["KO"],
    "纳指": ["QQQ"], "纳斯达克": ["QQQ"], "nasdaq": ["QQQ"], "qqq": ["QQQ"],
    "标普": ["SPY"], "大盘": ["SPY", "QQQ"], "sp500": ["SPY"], "spy": ["SPY"],
    "道指": ["DIA"], "道琼斯": ["DIA"], "dia": ["DIA"],
    "罗素": ["IWM"], "小盘": ["IWM"], "iwm": ["IWM"],
    "三倍芯片": ["SOXL"], "费半": ["SOXL", "SOXX", "SMH"], "半导体": ["SMH", "SOXL", "SOXX"], "芯片": ["NVDA", "SOXL", "SMH", "AMD"], "soxl": ["SOXL"],
    "三倍纳指": ["TQQQ"], "tqqq": ["TQQQ"],
    "做空纳指": ["SQQQ"], "sqqq": ["SQQQ"],
    "做空半导体": ["SOXS"], "soxs": ["SOXS"],
    "软件": ["IGV", "MSFT"], "igv": ["IGV"],
    "美债": ["TLT"], "国债": ["TLT"], "tlt": ["TLT"],
    "黄金": ["GLD"], "金价": ["GLD"], "现货黄金": ["GLD"], "xau": ["GLD"], "xauusd": ["GLD"], "gld": ["GLD"],
    "恐慌": ["VIXY"], "恐慌指数": ["VIXY"], "vixy": ["VIXY"],
    # 韩股永续 & 亚太指数
    "三星": ["SAMSUNG"], "三星电子": ["SAMSUNG"], "samsung": ["SAMSUNG"],
    "海力士": ["SKHYNIX"], "sk海力士": ["SKHYNIX"], "skhynix": ["SKHYNIX"], "skhy": ["SKHYNIX"],
    "韩国综指": ["^KS11"], "韩国指数": ["^KS11"], "韩股": ["^KS11"], "韩国": ["^KS11"], "kospi": ["^KS11"], "ks11": ["^KS11"], "^ks11": ["^KS11"],
    "koru": ["KORU"],
    "日经": ["^N225"], "日经225": ["^N225"], "日股": ["^N225"], "nikkei": ["^N225"], "n225": ["^N225"], "^n225": ["^N225"],
    "台股": ["^TWII"], "台湾加权": ["^TWII"], "加权指数": ["^TWII"], "twii": ["^TWII"], "^twii": ["^TWII"],
    "恒指": ["^HSI"], "恒生": ["^HSI"], "恒生指数": ["^HSI"], "港股": ["^HSI", "HSTECH"], "hsi": ["^HSI"], "^hsi": ["^HSI"],
    "恒科": ["HSTECH"], "恒生科技": ["HSTECH"], "hstech": ["HSTECH"],
    "科创50": ["000688"], "科创板": ["000688"], "000688": ["000688"],
    "创业板": ["399006"], "创业板指": ["399006"], "创指": ["399006"], "399006": ["399006"],
    # 核心 A 股 & 场内 ETF 中文/拼音别名
    "茅台": ["600519.SS"], "贵州茅台": ["600519.SS"], "600519": ["600519.SS"],
    "宁德": ["300750.SZ"], "宁德时代": ["300750.SZ"], "300750": ["300750.SZ"],
    "比亚迪": ["002594.SZ"], "002594": ["002594.SZ"],
    "中芯国际": ["688981.SS"], "中芯": ["688981.SS"], "688981": ["688981.SS"],
    "寒武纪": ["688256.SS"], "688256": ["688256.SS"],
    "中国平安": ["601318.SS"], "平安": ["601318.SS"], "601318": ["601318.SS"],
    "招商银行": ["600036.SS"], "招行": ["600036.SS"], "600036": ["600036.SS"],
    "中际旭创": ["300308.SZ"], "新易盛": ["300502.SZ"], "天孚通信": ["300394.SZ"],
    "沪深300": ["510300.SS"], "300etf": ["510300.SS"], "510300": ["510300.SS"],
    "科创芯片": ["588200.SS"], "科创芯片etf": ["588200.SS"], "588200": ["588200.SS"],
    "科创半导体": ["588170.SS"], "科创半导体etf": ["588170.SS"], "588170": ["588170.SS"],
    "通信etf": ["515880.SS"], "通信": ["515880.SS"], "515880": ["515880.SS"],
    "芯片etf": ["159995.SZ"], "159995": ["159995.SZ"],
    "机器人etf": ["159530.SZ"], "机器人": ["159530.SZ"], "159530": ["159530.SZ"],
    "黄金股etf": ["159562.SZ"], "黄金股": ["159562.SZ"], "159562": ["159562.SZ"],
    "证券etf": ["512880.SS"], "券商etf": ["512880.SS"], "券商": ["512880.SS"], "512880": ["512880.SS"],
    "银行etf": ["512800.SS"], "银行": ["512800.SS"], "512800": ["512800.SS"],
    "酒etf": ["512690.SS"], "白酒etf": ["512690.SS"], "白酒": ["512690.SS"], "512690": ["512690.SS"],
    "沪深300红利": ["512530.SS"], "红利etf": ["512530.SS"], "512530": ["512530.SS"],
    # 加密货币现货（币安 24H）
    "比特币": ["BTC-USD"], "大饼": ["BTC-USD"], "bitcoin": ["BTC-USD"], "btc-usd": ["BTC-USD"], "btcusdt": ["BTC-USD"], "btc": ["BTC-USD", "BTC"],
    "以太坊": ["ETH-USD"], "二饼": ["ETH-USD"], "ethereum": ["ETH-USD"], "eth-usd": ["ETH-USD"], "ethusdt": ["ETH-USD"], "eth": ["ETH-USD", "ETH"],
    "币安币": ["BNB-USD"], "bnb": ["BNB-USD"], "bnb-usd": ["BNB-USD"], "bnbusdt": ["BNB-USD"],
    "索拉纳": ["SOL-USD"], "solana": ["SOL-USD"], "sol": ["SOL-USD"], "sol-usd": ["SOL-USD"], "solusdt": ["SOL-USD"],
    "大零币": ["ZEC-USD"], "zcash": ["ZEC-USD"], "zec": ["ZEC-USD"], "zec-usd": ["ZEC-USD"], "zecusdt": ["ZEC-USD"],
    "瑞波": ["XRP-USD"], "瑞波币": ["XRP-USD"], "xrp": ["XRP-USD"], "xrpusdt": ["XRP-USD"],
    "狗狗币": ["DOGE-USD"], "dogecoin": ["DOGE-USD"], "doge": ["DOGE-USD"], "dogeusdt": ["DOGE-USD"],
    "sui-usd": ["SUI-USD"], "suiusdt": ["SUI-USD"],
    "link": ["LINK-USD"], "linkusdt": ["LINK-USD"],
    "雪崩": ["AVAX-USD"], "avax": ["AVAX-USD"], "avaxusdt": ["AVAX-USD"],
    "艾达": ["ADA-USD"], "艾达币": ["ADA-USD"], "ada": ["ADA-USD"], "adausdt": ["ADA-USD"],
    "莱特币": ["LTC-USD"], "ltc": ["LTC-USD"], "ltcusdt": ["LTC-USD"],
    "aave": ["AAVE-USD"], "aaveusdt": ["AAVE-USD"],
    "ton": ["TON-USD"], "tonusdt": ["TON-USD"],
    "dot": ["DOT-USD"], "near": ["NEAR-USD"], "arb": ["ARB-USD"], "op": ["OP-USD"], "apt": ["APT-USD"],
}

_STAGE_CN = {
    1: "第1阶段(筑底蓄势)",
    2: "第2阶段(主升多头)",
    3: "第3阶段(高位震荡)",
    4: "第4阶段(弱势下行)",
}

_CHECK_LOCAL_SEM = threading.Semaphore(2)
_MACRO_CACHE_LOCK = threading.Lock()
_MACRO_CACHE: Dict[str, Any] = {"ts": 0.0, "payload": None}


def _strip_bare_hr(text: str) -> str:
    lines = [ln for ln in str(text or "").splitlines() if not re.match(r"^\s*[-*_]{3,}\s*$", ln)]
    return "\n".join(lines).strip()


def _opt_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except Exception:
        return None


def is_cn_symbol(sym: str) -> bool:
    return bool(_CN_CANON_RE.match(str(sym or "").strip().upper()))


def is_apac_symbol(sym: str) -> bool:
    return str(sym or "").strip().upper() in _APAC_SPECS


def is_crypto_symbol(sym: str) -> bool:
    return bool(_CRYPTO_CANON_RE.match(str(sym or "").strip().upper()))


def normalize_crypto_symbol(raw: str) -> Optional[str]:
    s = str(raw or "").strip().upper()
    if not s or ".." in s or "\\" in s:
        return None
    for pat in (_CRYPTO_CANON_RE, _CRYPTO_USDT_RE, _CRYPTO_SLASH_RE):
        m = pat.match(s)
        if m:
            base = m.group(1)
            if base in _CRYPTO_RESERVED_TRADFI or base in _CRYPTO_BLOCKED_BASES:
                return None
            return f"{base}-USD"
    return None


def is_cn_etf_symbol(sym: str) -> bool:
    m = _CN_CANON_RE.match(str(sym or "").strip().upper())
    if not m:
        return False
    code6 = m.group(1)
    if code6 in _CN_INDEX_CODES:
        return False
    return code6.startswith(_CN_ETF_PREFIXES)


def normalize_cn_code(raw: str) -> Optional[str]:
    s = str(raw or "").strip().upper()
    m = _CN_CODE_INPUT_RE.match(s)
    if not m:
        return None
    prefix, code6, suffix = m.group(1), m.group(2), m.group(3)
    if suffix:
        return f"{code6}.{suffix}"
    if prefix == "SH":
        return f"{code6}.SS"
    if prefix in ("SZ", "BJ"):
        return f"{code6}.{prefix}"
    if code6.startswith(("600", "601", "603", "605", "688", "689", "50", "51", "52", "56", "58")):
        return f"{code6}.SS"
    if code6.startswith(("000", "001", "002", "003", "300", "301", "159", "16", "18")):
        return f"{code6}.SZ"
    if code6.startswith(("43", "83", "87", "920")):
        return f"{code6}.BJ"
    return None


def fmt_asset_price(val: Any, sym: str, meta: Optional[Dict[str, Any]] = None) -> str:
    fv = _opt_float(val)
    if fv is None or fv <= 0:
        return "--"
    up = str(sym or "").strip().upper()
    apac = _APAC_SPECS.get(up)
    if apac:
        cur = apac["currency"]
        dec = int(apac["decimals"])
        if cur == "PT":
            return f"{fv:,.{dec}f} pt"
        return f"${fv:.{dec}f}"
    m = meta if isinstance(meta, dict) else {}
    cur_m = str(m.get("currency") or "").upper()
    if is_cn_symbol(up) or cur_m == "CNY":
        is_etf = bool(m.get("is_etf")) or is_cn_etf_symbol(up)
        dec = int(m.get("decimals") or (3 if is_etf else 2))
        dec = 3 if dec == 3 else 2
        return f"¥{fv:.{dec}f}"
    if cur_m == "PT":
        return f"{fv:,.2f} pt"
    dec = 4 if fv < 1 else (3 if fv < 10 else 2)
    return f"${fv:.{dec}f}"


def fmt_turnover(val: Any, sym: str, meta: Optional[Dict[str, Any]] = None) -> str:
    fv = _opt_float(val)
    if fv is None or fv <= 0:
        return "--"
    up = str(sym or "").strip().upper()
    cur_m = str((meta or {}).get("currency") or "").upper()
    if is_cn_symbol(up) or cur_m == "CNY":
        if fv >= 1e8:
            return f"¥{fv / 1e8:.2f}亿"
        if fv >= 1e4:
            return f"¥{fv / 1e4:.0f}万"
        return f"¥{fv:.0f}"
    if _APAC_SPECS.get(up, {}).get("currency") == "PT":
        if fv >= 1e9:
            return f"{fv / 1e9:.2f}B"
        if fv >= 1e6:
            return f"{fv / 1e6:.1f}M"
        return f"{fv / 1e3:.0f}K"
    if fv >= 1e9:
        return f"${fv / 1e9:.2f}B"
    if fv >= 1e6:
        return f"${fv / 1e6:.1f}M"
    if fv >= 1e3:
        return f"${fv / 1e3:.0f}K"
    return f"${fv:.0f}"


def _default_http_get(url: str, timeout: float) -> Tuple[int, str]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "ZenoViewDiscordBridge/3.1",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read().decode("utf-8", errors="replace")
            return status, body
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        return int(exc.code), body


class ZenoViewStaticStore:
    """只读静态池缓存（美股 711 + A 股 399 核心 + A 股 7,201 全市场检索词典）。"""

    _FILES: Dict[str, str] = {
        "market_overview.json": "market_overview.json",
        "universe_screener.json": "universe_screener.json",
        "cn_screener.json": "cn/cn_screener.json",
        "cn_symbol_directory.json": "cn/cn_symbol_directory.json",
    }

    def __init__(
        self,
        cache_dir: str = DEFAULT_CACHE_DIR,
        remote_data_base: str = DEFAULT_REMOTE_DATA_BASE,
        allow_remote_sync: bool = False,
    ) -> None:
        self.cache_dir = os.path.realpath(cache_dir or DEFAULT_CACHE_DIR)
        self.static_dir = os.path.join(self.cache_dir, DEFAULT_STATIC_SUBDIR)
        self.local_repo_data_dir = os.path.join(BASE_DIR, "web-terminal", "public", "data")
        self.remote_data_base = remote_data_base.rstrip("/")
        self.allow_remote_sync = allow_remote_sync
        self._lock = threading.Lock()
        self._mem: Dict[str, Tuple[str, int, int, Any]] = {}
        self._last_sync_attempt = 0.0

    def _resolve_path(self, filename: str) -> Optional[str]:
        rel = self._FILES.get(filename, filename)
        cands = [
            os.path.join(self.static_dir, os.path.basename(filename)),
            os.path.join(self.local_repo_data_dir, rel),
        ]
        for p in cands:
            if os.path.exists(p):
                return p
        return None

    def ensure_static_files(
        self,
        force: bool = False,
        http_get_fn: Optional[Callable[[str, float], Tuple[int, str]]] = None,
    ) -> None:
        if not self.allow_remote_sync and not force:
            return
        now = time.time()
        with self._lock:
            if not force and (now - self._last_sync_attempt) < STATIC_SYNC_TTL_SEC:
                return
            self._last_sync_attempt = now

        getter = http_get_fn or _default_http_get
        os.makedirs(self.static_dir, exist_ok=True)
        for fname, rel in self._FILES.items():
            target = os.path.join(self.static_dir, os.path.basename(fname))
            if not force and os.path.exists(target):
                try:
                    if (now - os.stat(target).st_mtime) < STATIC_SYNC_TTL_SEC:
                        continue
                except OSError:
                    pass
            url = f"{self.remote_data_base}/{rel}"
            try:
                status, body = getter(url, 8.0)
                if int(status) == 200 and body:
                    json.loads(body)
                    tmp = target + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        f.write(body)
                    os.replace(tmp, target)
            except Exception:
                continue

    def _read_json(self, filename: str) -> Optional[Dict[str, Any]]:
        path = self._resolve_path(filename)
        if not path:
            if self.allow_remote_sync:
                self.ensure_static_files(force=False)
                path = self._resolve_path(filename)
        if not path or not os.path.exists(path):
            return None
        try:
            st = os.stat(path)
            key = os.path.abspath(path)
            with self._lock:
                cached = self._mem.get(filename)
                if cached and cached[0] == key and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
                    return cached[3]
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return None
            with self._lock:
                self._mem[filename] = (key, st.st_mtime_ns, st.st_size, data)
            return data
        except Exception:
            return None

    def get_market_overview(self) -> Optional[Dict[str, Any]]:
        return self._read_json("market_overview.json")

    def get_us_items(self) -> List[Dict[str, Any]]:
        doc = self._read_json("universe_screener.json")
        items = doc.get("items") if isinstance(doc, dict) else None
        return items if isinstance(items, list) else []

    def get_cn_items(self) -> List[Dict[str, Any]]:
        doc = self._read_json("cn_screener.json")
        items = doc.get("items") if isinstance(doc, dict) else None
        return items if isinstance(items, list) else []

    def get_cn_directory_rows(self) -> List[List[Any]]:
        doc = self._read_json("cn_symbol_directory.json")
        items = doc.get("items") if isinstance(doc, dict) else None
        return items if isinstance(items, list) else []

    def get_us_map(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for it in self.get_us_items():
            if isinstance(it, dict) and it.get("symbol"):
                out[str(it["symbol"]).upper()] = it
        return out

    def get_cn_map(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for it in self.get_cn_items():
            if isinstance(it, dict) and it.get("symbol"):
                out[str(it["symbol"]).upper()] = it
        return out

    def find_cn_directory_entry(self, sym: str) -> Optional[Tuple[str, str, str, bool]]:
        up = str(sym or "").strip().upper()
        code6 = up.split(".")[0]
        for row in self.get_cn_directory_rows():
            if not isinstance(row, list) or len(row) < 4:
                continue
            r_sym = str(row[0] or "").upper()
            r_code6 = r_sym.split(".")[0]
            if r_sym == up or r_code6 == code6:
                return (r_sym, str(row[1] or r_sym), str(row[2] or "").lower(), bool(row[3]))
        return None


_DEFAULT_STORE_LOCK = threading.Lock()
_DEFAULT_STORES: Dict[str, ZenoViewStaticStore] = {}


def get_static_store(cache_dir: str = DEFAULT_CACHE_DIR, allow_remote_sync: bool = True) -> ZenoViewStaticStore:
    key = os.path.realpath(cache_dir or DEFAULT_CACHE_DIR)
    with _DEFAULT_STORE_LOCK:
        st = _DEFAULT_STORES.get(key)
        if st is None:
            st = ZenoViewStaticStore(cache_dir=key, allow_remote_sync=allow_remote_sync)
            _DEFAULT_STORES[key] = st
        return st


def resolve_zenoview_symbol(
    query: str,
    store: Optional[ZenoViewStaticStore] = None,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """将用户输入解析至合法美股 / 5,000+ A股(.SS/.SZ/.BJ) / 亚太指数或韩股永续代码。"""
    raw = str(query or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw:
        return None
    if " · " in raw:
        raw = raw.split(" · ", 1)[0].strip()

    ql = raw.lower()
    qu = raw.upper()

    if qu in _APAC_SPECS:
        return qu
    if ql in ZENOVIEW_ALIASES:
        return ZENOVIEW_ALIASES[ql][0]
    crypto_canon = normalize_crypto_symbol(qu)
    if crypto_canon:
        return crypto_canon

    # APAC 指数 000688 / 399006 裸代码保留亚太索引，若带 .SS/.SZ 后缀或普通 6 位则按 A 股归一化
    cn_canon = normalize_cn_code(qu)
    if cn_canon and qu not in ("000688", "399006"):
        return cn_canon

    st = store or get_static_store()
    us_map = st.get_us_map()
    cn_map = st.get_cn_map()

    if qu in us_map:
        return qu
    if qu in cn_map:
        return qu

    # A 股 7,201 全市场词典精确/首字母/名称匹配
    dir_rows = st.get_cn_directory_rows()
    exact_cn: List[str] = []
    partial_cn: List[str] = []
    for row in dir_rows:
        if not isinstance(row, list) or len(row) < 4:
            continue
        r_sym = str(row[0] or "").upper()
        r_name = str(row[1] or "").strip().lower()
        r_py = str(row[2] or "").strip().lower()
        if r_name == ql or r_py == ql:
            exact_cn.append(r_sym)
        elif ql and (ql in r_name or r_py.startswith(ql)):
            partial_cn.append(r_sym)
    if exact_cn:
        return exact_cn[0]

    # 美股名称精确/唯一匹配
    for sym_u, it in us_map.items():
        if str(it.get("name") or "").strip().lower() == ql:
            return sym_u

    # 兼容老快照中额外名称匹配
    if isinstance(snapshot, dict):
        tks = snapshot.get("tickers") if isinstance(snapshot.get("tickers"), dict) else {}
        for sym_u, it in tks.items():
            if isinstance(it, dict) and str(it.get("name") or "").strip().lower() == ql:
                su = str(sym_u).upper()
                if _US_TICKER_RE.match(su) or su in _APAC_SPECS:
                    return su

    if len(partial_cn) == 1:
        return partial_cn[0]

    # 任意合法池外美股代码（SOXL / RBLX / APP / BRK.B）直接放行按需看盘
    if _US_TICKER_RE.match(qu):
        return qu

    if partial_cn:
        return partial_cn[0]

    return None


def build_zenoview_autocomplete_choices(
    query: str,
    store: Optional[ZenoViewStaticStore] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    limit: int = 25,
) -> List[Tuple[str, str]]:
    """构建支持美股核心+按需、5,000+ A 股（代码/中文/拼音）与亚太标的的 Autocomplete 列表（<=25 条，<=100 字符）。"""
    st = store or get_static_store()
    max_n = max(1, min(25, int(limit or 25)))
    raw = str(query or "").strip()
    ql = raw.lower()
    qu = raw.upper()

    us_items = st.get_us_items()
    cn_items = st.get_cn_items()
    dir_rows = st.get_cn_directory_rows()
    us_map = {str(x.get("symbol", "")).upper(): x for x in us_items if isinstance(x, dict)}
    cn_map = {str(x.get("symbol", "")).upper(): x for x in cn_items if isinstance(x, dict)}

    scored: List[Tuple[float, str, str]] = []
    seen_vals: set[str] = set()

    def _push(sc: float, sym: str, desc: str) -> None:
        su = sym.upper()
        if su in seen_vals:
            return
        seen_vals.add(su)
        lbl = f"{su} · {desc}" if desc and desc.upper() != su else su
        if len(lbl) > 100:
            lbl = lbl[:97] + "..."
        scored.append((sc, lbl, su[:100]))

    if not ql:
        for sym_u in ("NVDA", "QQQ", "SPY", "TSLA", "AMD", "MU", "SOXL"):
            it = us_map.get(sym_u)
            if it:
                _push(100.0, sym_u, f"{it.get('name', sym_u)} (美股 · Z{it.get('zeno_score', '--')})")
        for sym_u in ("600519.SS", "300750.SZ", "588200.SS", "002594.SZ"):
            it = cn_map.get(sym_u)
            if it:
                _push(95.0, sym_u, f"{it.get('name', sym_u)} (A股 · Z{it.get('zeno_score', '--')})")
        for sym_u in ("SAMSUNG", "SKHYNIX", "^KS11", "^N225", "^HSI"):
            sp = _APAC_SPECS[sym_u]
            _push(90.0, sym_u, f"{sp['name']} ({sp['cat']})")
        for it in us_items[:12]:
            sym_u = str(it.get("symbol") or "").upper()
            _push(70.0 + float(it.get("zeno_score") or 0) * 0.1, sym_u, f"{it.get('name', sym_u)} ({it.get('sector', '美股')})")
        scored.sort(key=lambda x: (-x[0], x[2]))
        return [(lbl, val) for _, lbl, val in scored[:max_n]]

    # 1. Alias 优先
    if ql in ZENOVIEW_ALIASES:
        for sym in ZENOVIEW_ALIASES[ql]:
            su = sym.upper()
            it = us_map.get(su) or cn_map.get(su)
            if it:
                mkt = "A股" if is_cn_symbol(su) else "美股"
                _push(120.0, su, f"{it.get('name', su)} ({mkt} · Z{it.get('zeno_score', '--')})")
            elif su in _CRYPTO_SPECS:
                _push(122.0, su, f"{_CRYPTO_SPECS[su]} (加密货币现货 · 币安 24H)")
            elif su in _CRYPTO_COLLISION_ETFS:
                _push(119.0, su, _CRYPTO_COLLISION_ETFS[su])
            elif su in _APAC_SPECS:
                _push(120.0, su, f"{_APAC_SPECS[su]['name']} ({_APAC_SPECS[su]['cat']})")
            else:
                _push(118.0, su, "ZenoView 按需看盘")

    # 1b. 加密货币现货匹配与防撞车（BTC/ETH 同列现货+ETF；BNB/SOL/ZEC 置顶现货）
    norm_crypto_q = normalize_crypto_symbol(qu)
    if norm_crypto_q:
        _push(121.0, norm_crypto_q, f"{_CRYPTO_SPECS.get(norm_crypto_q, norm_crypto_q)} (加密货币现货 · 币安 24H)")
    for c_sym, c_name in _CRYPTO_SPECS.items():
        c_base = c_sym.split("-", 1)[0].lower()
        if c_base == ql or c_sym.lower().startswith(ql) or ql in c_name.lower():
            sc_c = 119.0 if c_base == ql else 86.0
            _push(sc_c, c_sym, f"{c_name} (加密货币现货 · 币安 24H)")

    # 2. APAC
    for sym_u, sp in _APAC_SPECS.items():
        nm_l = sp["name"].lower()
        if sym_u.lower().startswith(ql) or ql in nm_l or ql in sym_u.lower():
            sc = 112.0 if sym_u == qu or nm_l == ql else 85.0
            _push(sc, sym_u, f"{sp['name']} ({sp['cat']})")

    # 3. 美股核心 711
    for it in us_items:
        sym_u = str(it.get("symbol") or "").upper()
        nm = str(it.get("name") or sym_u)
        sec = str(it.get("sector") or "")
        if sym_u == qu:
            sc = 115.0
        elif sym_u.startswith(qu):
            sc = 96.0
        elif ql in sym_u.lower() or ql in nm.lower() or ql in sec.lower():
            sc = 75.0
        else:
            continue
        _push(sc + float(it.get("zeno_score") or 0) * 0.05, sym_u, f"{nm} ({sec or '美股'})")

    # 4. A 股核心 399
    for it in cn_items:
        sym_u = str(it.get("symbol") or "").upper()
        code6 = sym_u.split(".")[0]
        nm = str(it.get("name") or sym_u)
        py = str(it.get("py") or "").lower()
        sec = str(it.get("sector") or "A股")
        if code6 == qu or sym_u == qu or nm.lower() == ql or py == ql:
            sc = 114.0
        elif code6.startswith(qu) or py.startswith(ql) or nm.lower().startswith(ql):
            sc = 94.0
        elif ql in code6 or ql in nm.lower() or ql in py:
            sc = 72.0
        else:
            continue
        _push(sc + float(it.get("zeno_score") or 0) * 0.05, sym_u, f"{nm} ({sec})")

    # 5. A 股 7,201 全市场词典（池外直查）
    dir_hits = 0
    for row in dir_rows:
        if dir_hits >= 15:
            break
        if not isinstance(row, list) or len(row) < 4:
            continue
        sym_u = str(row[0] or "").upper()
        if sym_u in seen_vals:
            continue
        code6 = sym_u.split(".")[0]
        nm = str(row[1] or sym_u)
        py = str(row[2] or "").lower()
        is_etf = bool(row[3])
        if code6 == qu or nm.lower() == ql or py == ql:
            sc = 110.0
        elif code6.startswith(qu) or py.startswith(ql) or nm.lower().startswith(ql):
            sc = 88.0
        elif ql in code6 or ql in nm.lower() or ql in py:
            sc = 65.0
        else:
            continue
        dir_hits += 1
        _push(sc, sym_u, f"{nm} ({'A股ETF · 按需' if is_etf else 'A股 · 全市场按需'})")

    # 6. 池外任意合法代码直达兜底
    cn_direct = normalize_cn_code(qu)
    if cn_direct and cn_direct not in seen_vals and qu not in ("000688", "399006"):
        _push(108.0, cn_direct, "A股 · 按需实时看盘")
    elif _US_TICKER_RE.match(qu) and qu not in seen_vals:
        _push(108.0, qu, "美股 · 池外按需实时看盘")

    scored.sort(key=lambda x: (-x[0], x[2]))
    return [(lbl, val) for _, lbl, val in scored[:max_n]]


def fetch_zenoview_macro_pulse(
    api_base: str = DEFAULT_API_BASE,
    timeout: float = 1.5,
    http_get_fn: Optional[Callable[[str, float], Tuple[int, str]]] = None,
) -> Optional[Dict[str, Any]]:
    now = time.time()
    if http_get_fn is None:
        with _MACRO_CACHE_LOCK:
            if _MACRO_CACHE["payload"] is not None and (now - float(_MACRO_CACHE["ts"])) < MACRO_MEM_TTL_SEC:
                return _MACRO_CACHE["payload"]

    getter = http_get_fn or _default_http_get
    url = f"{api_base.rstrip('/')}/api/macro_pulse"
    try:
        st, body = getter(url, float(timeout))
        if int(st) == 200 and body:
            doc = json.loads(body)
            if isinstance(doc, dict) and doc.get("available"):
                if http_get_fn is None:
                    with _MACRO_CACHE_LOCK:
                        _MACRO_CACHE["ts"] = time.time()
                        _MACRO_CACHE["payload"] = doc
                return doc
    except Exception:
        pass
    return None


def _load_stale_ondemand_chart(
    symbol: str,
    cache_dir: str = DEFAULT_CACHE_DIR,
    max_age_sec: float = 48 * 3600.0,
) -> Optional[Dict[str, Any]]:
    """当上游冷拉超时或暂时失败时，回退读取 48 小时内同源磁盘日线缓存，保证仍有完整图表数据。"""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    safe = re.sub(r"[^A-Za-z0-9_.\-]", "_", f"chart_{sym}_1d")
    cpath = os.path.join(cache_dir or DEFAULT_CACHE_DIR, "zenoview_ondemand", f"{safe}.json")
    try:
        if not os.path.exists(cpath):
            return None
        if (time.time() - os.path.getmtime(cpath)) > float(max_age_sec):
            return None
        with open(cpath, "r", encoding="utf-8") as f:
            doc = json.load(f)
        if isinstance(doc, dict) and isinstance(doc.get("bars"), list) and doc["bars"]:
            return doc
    except Exception:
        return None
    return None


def fetch_zenoview_check_bundle(
    symbol: str,
    store: Optional[ZenoViewStaticStore] = None,
    api_base: str = DEFAULT_API_BASE,
    cache_dir: str = DEFAULT_CACHE_DIR,
    timeout_sec: float = DEFAULT_CHECK_TIMEOUT_SEC,
    http_get_fn: Optional[Callable[[str, float], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """从本机 8789 只读服务并发/限时拉取个股全套诊断数据（总预算 22.0s，冷拉 504 自动重试 1 次 + 磁盘缓存兜底）。"""
    sym = str(symbol or "").strip().upper()
    st = store or get_static_store(cache_dir=cache_dir)
    getter = http_get_fn or _default_http_get
    base = api_base.rstrip("/")
    deadline = time.monotonic() + float(timeout_sec)

    acquired = _CHECK_LOCAL_SEM.acquire(timeout=2.5)
    if not acquired:
        return {"status": "busy", "symbol": sym}

    try:
        chart_url = f"{base}/api/chart?symbol={urllib.parse.quote(sym)}&tf=1d"
        chart_doc: Optional[Dict[str, Any]] = None
        stale_fallback = False
        fail_status = "error"
        fail_reason = "upstream_unavailable"

        for attempt in range(2):
            rem = max(1.0, deadline - time.monotonic())
            try:
                code, raw = getter(chart_url, min(15.0, rem))
            except (TimeoutError, socket.timeout):
                fail_status = "timeout"
                fail_reason = "timeout"
                if attempt == 0 and (deadline - time.monotonic()) > 2.0:
                    time.sleep(0.02 if http_get_fn is not None else 0.35)
                    continue
                break
            except Exception as exc:
                if "timed out" in str(exc).lower():
                    fail_status = "timeout"
                    fail_reason = "timeout"
                    if attempt == 0 and (deadline - time.monotonic()) > 2.0:
                        time.sleep(0.02 if http_get_fn is not None else 0.35)
                        continue
                    break
                fail_status = "error"
                fail_reason = str(exc)
                break

            code_i = int(code)
            if code_i == 503:
                return {"status": "busy", "symbol": sym}
            if code_i == 504:
                fail_status = "timeout"
                fail_reason = "HTTP 504"
                if attempt == 0 and (deadline - time.monotonic()) > 2.0:
                    time.sleep(0.02 if http_get_fn is not None else 0.35)
                    continue
                break
            if code_i != 200 or not raw:
                fail_status = "error"
                fail_reason = f"HTTP {code_i}"
                break

            try:
                parsed_doc = json.loads(raw)
            except Exception:
                fail_status = "error"
                fail_reason = "invalid_json"
                break
            if not isinstance(parsed_doc, dict) or not isinstance(parsed_doc.get("bars"), list) or not parsed_doc["bars"]:
                fail_status = "error"
                fail_reason = "empty_bars"
                break
            chart_doc = parsed_doc
            break

        if chart_doc is None:
            if fail_status == "timeout" or fail_reason in ("HTTP 502", "HTTP 504"):
                stale_doc = _load_stale_ondemand_chart(sym, cache_dir=cache_dir)
                if stale_doc is not None:
                    chart_doc = stale_doc
                    stale_fallback = True
            if chart_doc is None:
                out_err: Dict[str, Any] = {"status": fail_status, "symbol": sym}
                if fail_status != "timeout":
                    out_err["reason"] = fail_reason
                return out_err

        cn_sym = is_cn_symbol(sym)
        apac_sym = is_apac_symbol(sym)
        crypto_sym = is_crypto_symbol(sym)

        options_doc: Optional[Dict[str, Any]] = None
        ai_doc: Optional[Dict[str, Any]] = None
        live_quote: Optional[Dict[str, Any]] = None

        rem = deadline - time.monotonic()
        if rem > 0.6 and (not cn_sym) and (not apac_sym) and (not crypto_sym):
            try:
                oc, ob = getter(f"{base}/api/options_wall?symbol={urllib.parse.quote(sym)}", min(2.0, rem))
                if int(oc) == 200 and ob:
                    options_doc = json.loads(ob)
            except Exception:
                options_doc = None

        rem = deadline - time.monotonic()
        if rem > 0.4 and (not crypto_sym):
            try:
                ac, ab = getter(f"{base}/api/ai_prediction?symbol={urllib.parse.quote(sym)}", min(1.5, rem))
                if int(ac) == 200 and ab:
                    ai_doc = json.loads(ab)
            except Exception:
                ai_doc = None

        rem = deadline - time.monotonic()
        macro_doc = (
            fetch_zenoview_macro_pulse(api_base=base, timeout=min(1.2, max(0.3, rem)), http_get_fn=http_get_fn)
            if (rem > 0.3 and not crypto_sym)
            else None
        )

        # 实时价叠加：加密货币走 7x24 /api/quote；A股用 /api/cn_quotes；美股优先读本地 live_quotes.json
        if crypto_sym:
            rem = deadline - time.monotonic()
            if rem > 0.3:
                try:
                    qc, qb = getter(f"{base}/api/quote?symbol={urllib.parse.quote(sym)}", min(2.5, rem))
                    if int(qc) == 200 and qb:
                        q_row = json.loads(qb)
                        if isinstance(q_row, dict) and _opt_float(q_row.get("p")):
                            live_quote = q_row
                except Exception:
                    pass
        elif cn_sym:
            rem = deadline - time.monotonic()
            if rem > 0.3:
                try:
                    qc, qb = getter(f"{base}/api/cn_quotes?symbols={urllib.parse.quote(sym)}", min(3.0, rem))
                    if int(qc) == 200 and qb:
                        qdoc = json.loads(qb)
                        q_row = ((qdoc.get("quotes") or {}) if isinstance(qdoc, dict) else {}).get(sym)
                        if isinstance(q_row, dict) and _opt_float(q_row.get("p")):
                            q_copy = dict(q_row)
                            if qdoc.get("market_status"):
                                q_copy["market_status"] = qdoc.get("market_status")
                            live_quote = q_copy
                except Exception:
                    pass
        elif not apac_sym:
            lq_path = os.path.join(cache_dir or DEFAULT_CACHE_DIR, "live_quotes.json")
            if os.path.exists(lq_path):
                try:
                    with open(lq_path, "r", encoding="utf-8") as f:
                        lq_all = json.load(f)
                    q_row = ((lq_all.get("q") or {}) if isinstance(lq_all, dict) else {}).get(sym)
                    if isinstance(q_row, dict) and (_opt_float(q_row.get("p")) or _opt_float(q_row.get("ep"))):
                        live_quote = dict(q_row)
                        if lq_all.get("session"):
                            live_quote["_session"] = str(lq_all.get("session")).upper()
                except Exception:
                    pass
            if live_quote is None and (deadline - time.monotonic()) > 0.4:
                try:
                    lc, lb = getter(f"{base}/api/live_quotes_v2.json", min(1.0, deadline - time.monotonic()))
                    if int(lc) == 200 and lb:
                        lq2 = json.loads(lb)
                        q_row = ((lq2.get("q") or {}) if isinstance(lq2, dict) else {}).get(sym)
                        if isinstance(q_row, dict) and (_opt_float(q_row.get("p")) or _opt_float(q_row.get("ep"))):
                            live_quote = dict(q_row)
                            if lq2.get("session"):
                                live_quote["_session"] = str(lq2.get("session")).upper()
                except Exception:
                    pass

        pool_row = st.get_cn_map().get(sym) if cn_sym else st.get_us_map().get(sym)
        if pool_row is None and cn_sym:
            dir_hit = st.find_cn_directory_entry(sym)
            if dir_hit:
                pool_row = {"symbol": dir_hit[0], "name": dir_hit[1], "is_etf": dir_hit[3], "currency": "CNY"}

        return {
            "status": "ok",
            "symbol": sym,
            "chart": chart_doc,
            "options_wall": options_doc,
            "ai_prediction": ai_doc,
            "macro_pulse": macro_doc,
            "live_quote": live_quote,
            "pool_row": pool_row,
            "stale_fallback": stale_fallback,
        }
    finally:
        _CHECK_LOCAL_SEM.release()


def _vol_color_cn_desc(vol_color: Any, chg_pct: Optional[float]) -> str:
    vc = str(vol_color or "NEUTRAL").upper()
    if vc == "BLUE":
        return "放量大买（巨额资金进场）"
    if vc == "RED":
        return "放量砸盘（巨额资金流出）"
    if vc == "PURPLE":
        return "极致缩量（交投清淡/蓄势）"
    if chg_pct is not None and chg_pct > 0:
        return "常规温和放量/平稳"
    return "常规成交量"


def _build_check_error_embed(title: str, desc: str, color: int = 0xF59E0B, footer: str = "ZenoView 芝诺视界 · https://zenoview.app") -> Dict[str, Any]:
    return {
        "title": title,
        "description": _strip_bare_hr(f"{desc}\n\n📊 前往 ZenoView 查看完整图表：{DEFAULT_WEB_URL}"),
        "color": color,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": footer},
    }


def build_zenoview_check_embed_dict(
    query: str,
    store: Optional[ZenoViewStaticStore] = None,
    snapshot: Optional[Dict[str, Any]] = None,
    bundle: Optional[Dict[str, Any]] = None,
    api_base: str = DEFAULT_API_BASE,
    cache_dir: str = DEFAULT_CACHE_DIR,
    http_get_fn: Optional[Callable[[str, float], Tuple[int, str]]] = None,
) -> Dict[str, Any]:
    """构建 `/check` 与 https://zenoview.app 100% 同源的诊断 Embed 字典。"""
    st = store or get_static_store(cache_dir=cache_dir)
    sym = resolve_zenoview_symbol(query, store=st, snapshot=snapshot)
    if not sym:
        cands = build_zenoview_autocomplete_choices(query, store=st, snapshot=snapshot, limit=5)
        sug = "、".join(val for _, val in cands[:5])
        hint = f"\n你是不是想查：**{sug}**？" if sug else ""
        return _build_check_error_embed(
            f"🔎 未能识别标的 `{str(query or '').strip()}`",
            f"支持输入美股（`NVDA`、`SOXL`）、5,000+ A 股（`600519`、`茅台`、`588200`）或加密货币现货（`BTC-USD`、`SOL`、`ZEC`、`比特币`）。{hint}",
            color=0xF59E0B,
        )

    res = bundle or fetch_zenoview_check_bundle(
        sym, store=st, api_base=api_base, cache_dir=cache_dir, http_get_fn=http_get_fn
    )
    status = str(res.get("status") or "error")
    if status == "busy":
        return _build_check_error_embed(
            f"⏳ {sym} · 当前实时算力繁忙",
            "8789 实时计算引擎当前并发已满，请 **3 秒后重试**。",
            color=0xF59E0B,
        )
    if status == "timeout":
        return _build_check_error_embed(
            f"⏱️ {sym} · 实时拉取超时",
            "上游行情响应较慢（已自动重试仍超时），请稍后重试或直接在网页端打开查看。",
            color=0xF59E0B,
        )
    if status != "ok":
        return _build_check_error_embed(
            f"⚠️ 暂未获取到 {sym} 的日线数据",
            f"请确认代码是否正确，或稍后重试（原因：`{res.get('reason') or 'upstream_unavailable'}`）。",
            color=0xEF4444,
        )

    chart = res["chart"]
    bars: List[Dict[str, Any]] = chart.get("bars") or []
    meta = chart.get("meta") if isinstance(chart.get("meta"), dict) else {}
    pool_row = res.get("pool_row") if isinstance(res.get("pool_row"), dict) else {}
    live_q = res.get("live_quote") if isinstance(res.get("live_quote"), dict) else None
    sr = chart.get("sr_ladder") if isinstance(chart.get("sr_ladder"), dict) else None
    options_wall = res.get("options_wall") if isinstance(res.get("options_wall"), dict) else None
    ai_pred = res.get("ai_prediction") if isinstance(res.get("ai_prediction"), dict) else None
    macro = res.get("macro_pulse") if isinstance(res.get("macro_pulse"), dict) else None

    cn_sym = is_cn_symbol(sym) or str(meta.get("currency") or "").upper() == "CNY"
    apac_sym = is_apac_symbol(sym)
    crypto_sym = is_crypto_symbol(sym) or str(meta.get("market") or "").upper() == "CRYPTO"
    apac_spec = _APAC_SPECS.get(sym, {})

    last_bar = bars[-1]
    prev_bar = bars[-2] if len(bars) >= 2 else None
    close_px = _opt_float(last_bar.get("close"))
    prev_px = _opt_float(prev_bar.get("close")) if prev_bar else None

    live_p = _opt_float((live_q or {}).get("p"))
    live_c = _opt_float((live_q or {}).get("c"))
    live_ep = _opt_float((live_q or {}).get("ep"))
    live_ec = _opt_float((live_q or {}).get("ec"))
    eff_sess = str((live_q or {}).get("_session") or (macro or {}).get("session_code") or "").upper()
    is_us_ext_sess = (
        (not cn_sym)
        and (not apac_sym)
        and (not crypto_sym)
        and eff_sess in ("PRE_MARKET", "POST_MARKET", "AFTER_HOURS", "OVERNIGHT", "OVERNIGHT_23X5", "MAINTENANCE_PAUSE")
        and (live_ep is not None and live_ep > 0)
    )

    reg_ref_px = live_p if (live_p and live_p > 0) else close_px
    reg_ref_chg = live_c
    if is_us_ext_sess:
        spot_px = live_ep
        if live_ec is not None:
            chg_pct = live_ec
        elif reg_ref_px and reg_ref_px > 0:
            chg_pct = ((live_ep / reg_ref_px) - 1.0) * 100.0
        else:
            chg_pct = None
        if eff_sess == "PRE_MARKET":
            px_label = "盘前价"
        elif eff_sess in ("POST_MARKET", "AFTER_HOURS"):
            px_label = "盘后价"
        elif eff_sess in ("OVERNIGHT", "OVERNIGHT_23X5"):
            px_label = "夜盘价"
        else:
            px_label = "盘外价"
    else:
        spot_px = reg_ref_px
        px_label = "现价"
        if live_c is not None:
            chg_pct = live_c
        elif spot_px and prev_px and prev_px > 0:
            chg_pct = ((spot_px / prev_px) - 1.0) * 100.0
        else:
            chg_pct = _opt_float(pool_row.get("chg_1d"))

    # 显示名称去重（避免 AAPL · AAPL）
    raw_name = str(
        apac_spec.get("name")
        or _CRYPTO_SPECS.get(sym)
        or meta.get("display_name")
        or meta.get("name")
        or pool_row.get("name")
        or ""
    ).strip()
    display_name = "" if (not raw_name or raw_name.upper() == sym) else raw_name
    title_core = f"{sym} · {display_name}" if display_name else sym

    stage_num = int(_opt_float(meta.get("stage")) or _opt_float(pool_row.get("stage")) or 1)
    stage_txt = _STAGE_CN.get(stage_num, f"第{stage_num}阶段")
    zeno_score = _opt_float(pool_row.get("zeno_score")) or _opt_float(meta.get("zeno_score"))
    tight_score = _opt_float(pool_row.get("tightness")) or _opt_float(pool_row.get("tight_score"))

    # 最近一次白盒日线信号 (BUY / TRIM / SELL)
    last_sig = None
    last_sig_date = None
    bars_ago = 0
    for idx in range(len(bars) - 1, -1, -1):
        sig_val = bars[idx].get("signal")
        if sig_val in ("BUY", "TRIM", "SELL"):
            last_sig = sig_val
            last_sig_date = str(bars[idx].get("time") or "")[:10]
            bars_ago = (len(bars) - 1) - idx
            break

    if last_sig == "BUY":
        sig_emoji = "🟢"
        color = 0x10B981
    elif last_sig == "TRIM":
        sig_emoji = "🟡"
        color = 0xF59E0B
    elif last_sig == "SELL":
        sig_emoji = "🔴"
        color = 0xEF4444
    else:
        sig_emoji = "🟢" if stage_num == 2 else ("🔴" if stage_num == 4 else "🟡")
        color = 0x10B981 if stage_num == 2 else (0xEF4444 if stage_num == 4 else 0x38BDF8)

    if last_sig:
        ago_txt = "今日最新触发" if bars_ago == 0 else f"{bars_ago} 个交易日前"
        sig_line = f"• **日线信号**：{sig_emoji} **{last_sig}**（`{last_sig_date}` · {ago_txt}）"
    else:
        sig_line = "• **日线信号**：近期无明确 BUY/TRIM/SELL 触发"

    checkup = last_bar.get("checkup") if isinstance(last_bar.get("checkup"), dict) else {}
    good_list = checkup.get("good") if isinstance(checkup.get("good"), list) else []
    bad_list = checkup.get("bad") if isinstance(checkup.get("bad"), list) else []
    top_evts = [f"+{x}" for x in good_list[:2]] + [f"-{x}" for x in bad_list[:2]]
    evt_summary = "｜".join(top_evts[:3]) if top_evts else "当日无显著异动"

    ema10 = _opt_float(last_bar.get("ema10"))
    dist10_s = f"{((spot_px / ema10) - 1.0) * 100.0:+.1f}%" if (spot_px and ema10 and ema10 > 0) else "--"
    dvol_val = _opt_float(last_bar.get("dollar_vol"))
    vol_desc = _vol_color_cn_desc(last_bar.get("vol_color"), chg_pct)

    px_str = fmt_asset_price(spot_px, sym, meta)
    chg_str = f"{chg_pct:+.2f}%" if chg_pct is not None else "--"
    score_suffix = (
        " ｜ 币安 24H 现货"
        if crypto_sym
        else (
            f" ｜ **Zeno 分 {int(zeno_score)}**" + (f" · 紧度 **{int(tight_score)}**" if tight_score is not None else "")
            if zeno_score is not None and (sym in st.get_us_map() or sym in st.get_cn_map())
            else " ｜ 池外实时按需"
        )
    )
    market_tag = "加密货币" if crypto_sym else ("A股" if cn_sym else ("亚太" if apac_sym else "美股"))

    reg_ref_part = ""
    if is_us_ext_sess and reg_ref_px and reg_ref_px > 0:
        reg_px_s = fmt_asset_price(reg_ref_px, sym, meta)
        reg_chg_s = f" `{reg_ref_chg:+.2f}%`" if reg_ref_chg is not None else ""
        reg_ref_part = f" ｜ 收盘 `{reg_px_s}`{reg_chg_s}"

    desc_lines = [
        f"💰 **{px_label}**：`{px_str}`（`{chg_str}`）{reg_ref_part}｜ **{stage_txt}**{score_suffix}",
        sig_line,
        f"• **逐日体检**：好 **{len(good_list)}** / 坏 **{len(bad_list)}**（{evt_summary}）",
        f"• **均线与量能**：距 10EMA `{dist10_s}` ｜ 成交额 `{fmt_turnover(dvol_val, sym, meta)}`（{vol_desc}）",
    ]

    fields: List[Dict[str, Any]] = []

    # Field 1: 同源撑压天梯 & S1 猎杀区
    if sr:
        def _lv(k: str) -> str:
            v = _opt_float(sr.get(k))
            if v is None or v <= 0:
                return "--"
            pct_s = f" ({((v / spot_px) - 1.0) * 100.0:+.1f}%)" if (spot_px and spot_px > 0) else ""
            return f"{fmt_asset_price(v, sym, meta)}{pct_s}"

        hz = sr.get("hunt_zone") if isinstance(sr.get("hunt_zone"), list) and len(sr["hunt_zone"]) == 2 else None
        hz_s = (
            f"`{fmt_asset_price(hz[0], sym, meta)} ~ {fmt_asset_price(hz[1], sym, meta)}`"
            if hz
            else "--"
        )
        buf_pct = sr.get("buffer_pct")
        buf_tag = f" (-{buf_pct}%)" if buf_pct is not None else ""
        sr_lines = [
            f"• 强阻 `R2`: {_lv('r2')} ｜ 压力 `R1`: {_lv('r1')}",
            f"• 支撑 `S1`: {_lv('s1')} ｜ 防守 `SL`: {_lv('sl')} ｜ 深撑 `S2`: {_lv('s2')}",
            f"• **S1 猎杀区{buf_tag}**：{hz_s}",
        ]
        # 美股系统性普跌联动警告（绝不误触 A 股、亚太或加密货币）
        selloff = (macro or {}).get("broad_selloff") if isinstance((macro or {}).get("broad_selloff"), dict) else {}
        if (not cn_sym) and (not apac_sym) and (not crypto_sym) and str(selloff.get("level") or "").upper() == "SEVERE":
            sr_lines.append("• ⚠️ **全市场普跌 · S1 易击穿禁抄底**（优先参考防守 SL 或空仓观望）")

        fields.append({
            "name": "🧭 撑压天梯 & S1 猎杀区",
            "value": _strip_bare_hr("\n".join(sr_lines))[:1024],
            "inline": False,
        })

    # Field 2: 美股期权墙（A 股/亚太/加密货币及无期权标的自动隐藏）
    if (
        (not cn_sym)
        and (not apac_sym)
        and (not crypto_sym)
        and isinstance(options_wall, dict)
        and options_wall.get("has_options") is True
        and (options_wall.get("call_wall") is not None or options_wall.get("put_wall") is not None)
    ):
        cw = fmt_asset_price(options_wall.get("call_wall"), sym, meta)
        pw = fmt_asset_price(options_wall.get("put_wall"), sym, meta)
        el = fmt_asset_price(options_wall.get("exp_low"), sym, meta)
        eh = fmt_asset_price(options_wall.get("exp_high"), sym, meta)
        spct = _opt_float(options_wall.get("straddle_pct"))
        pcr = _opt_float(options_wall.get("pcr_vol"))
        exp = str(options_wall.get("expiry") or "--")
        opt_lines = [
            f"• **CALL 墙压力**：`{cw}`（OI {int(options_wall.get('call_wall_oi') or 0):,}）｜ **PUT 墙支撑**：`{pw}`（OI {int(options_wall.get('put_wall_oi') or 0):,}）",
            f"• **本周预期波动 ({exp})**：`{el} ~ {eh}`" + (f"（±{spct:.1f}%）" if spct is not None else "") + (f" ｜ PCR `{pcr:.2f}`" if pcr is not None else ""),
        ]
        fields.append({
            "name": "🧱 期权墙 · 机构筹码锚点",
            "value": _strip_bare_hr("\n".join(opt_lines))[:1024],
            "inline": False,
        })

    # Field 3: AI 5 年多空校准胜率（仅 covered == True 时显示）
    if isinstance(ai_pred, dict) and ai_pred.get("covered") is True:
        l_win = _opt_float(ai_pred.get("long_win_rate"))
        s_win = _opt_float(ai_pred.get("short_win_rate"))
        l_tp = fmt_asset_price(ai_pred.get("long_target"), sym, meta)
        l_sl = fmt_asset_price(ai_pred.get("long_stop"), sym, meta)
        l_rr = _opt_float(ai_pred.get("long_rr"))
        s_rr = _opt_float(ai_pred.get("short_rr"))
        bias = "震荡 / 观望"
        if l_win is not None and l_win >= 55 and (s_win is None or l_win - s_win >= 5):
            bias = "偏多占优"
        elif s_win is not None and s_win >= 55 and (l_win is None or s_win - l_win >= 5):
            bias = "偏空占优"
        ai_lines = [
            f"• **多空校准胜率**：做多 **{l_win:.1f}%** vs 做空 **{s_win:.1f}%**（{bias}）"
            if (l_win is not None and s_win is not None)
            else f"• **校准胜率**：做多 `{l_win or '--'}%` / 做空 `{s_win or '--'}%`",
            f"• **参考多标盈亏**：止盈 `{l_tp}` ｜ 止损 `{l_sl}`" + (f" ｜ RR `{l_rr:.2f}`" if l_rr else "") + (f"（空 RR `{s_rr:.2f}`）" if s_rr else ""),
        ]
        path_sum = ((ai_pred.get("path_15d") or {}) if isinstance(ai_pred.get("path_15d"), dict) else {}).get("summary")
        if path_sum:
            ai_lines.append(f"• **15日路径**：{path_sum}")
        fields.append({
            "name": "🤖 AI 5年多空校准胜率",
            "value": _strip_bare_hr("\n".join(ai_lines))[:1024],
            "inline": False,
        })

    desc_lines.append(f"\n📊 在 ZenoView 查看完整交互图表：{DEFAULT_WEB_URL}")
    if crypto_sym:
        sess_lbl = "币安 24H 现货实时" if live_q else "币安 24H 现货"
        upd_ts = str(last_bar.get("time") or "")
    elif cn_sym:
        m_st = str((live_q or {}).get("market_status") or "").upper()
        sess_lbl = "A股盘中实时" if m_st == "OPEN" else "A股闭市快照"
        upd_ts = str(last_bar.get("time") or "")
    else:
        sess_lbl = str((macro or {}).get("session_name") or "日K/实时同源")
        upd_ts = str((macro or {}).get("updated_at_et") or last_bar.get("time") or "")
    if res.get("stale_fallback"):
        sess_lbl = f"{sess_lbl} · 缓存兜底"
    footer_txt = f"ZenoView · {market_tag}新看盘 ({sess_lbl}) ｜ {upd_ts}"

    return {
        "title": f"{sig_emoji} {title_core}",
        "description": _strip_bare_hr("\n".join(desc_lines)),
        "color": color,
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": footer_txt},
    }


def build_zenoview_top5_embed_dict(
    market: str = "US",
    store: Optional[ZenoViewStaticStore] = None,
    cache_dir: str = DEFAULT_CACHE_DIR,
) -> Dict[str, Any]:
    """构建 `/top5` ZenoView 强势榜 Embed 字典（支持美股 / A股切换）。"""
    st = store or get_static_store(cache_dir=cache_dir)
    mkt_u = "CN" if str(market or "US").strip().upper() in ("CN", "A股", "ASHARE", "CN_A") else "US"
    now_iso = datetime.now(timezone.utc).isoformat()

    if mkt_u == "CN":
        raw_items = st.get_cn_items()
        cands = [x for x in raw_items if isinstance(x, dict) and (_opt_float(x.get("avg_dvol_20d")) or 0) >= 300_000_000]
        if len(cands) < 5:
            cands = [x for x in raw_items if isinstance(x, dict)]
        cands.sort(key=lambda x: (-int(x.get("zeno_score") or 0), -float(x.get("avg_dvol_20d") or 0)))
        title = "🇨🇳 A股强势领涨 · Top 5（ZenoView 新看盘）"
        headline = "筛选 20日均成交额 ≥ ¥3亿 的核心高流动性标的，按 Zeno 强弱综合分排序："
        footer = "ZenoView A股核心池 (沪深300基准 · 零未来因子)"
    else:
        raw_items = st.get_us_items()
        cands = [
            x
            for x in raw_items
            if isinstance(x, dict)
            and str(x.get("asset_type") or "stock") != "inverse_etf"
            and (_opt_float(x.get("avg_dvol_20d")) or 0) >= 50_000_000
        ]
        if len(cands) < 5:
            cands = [x for x in raw_items if isinstance(x, dict) and str(x.get("asset_type") or "") != "inverse_etf"]
        cands.sort(key=lambda x: (-int(x.get("zeno_score") or 0), -float(x.get("avg_dvol_20d") or 0)))
        title = "🇺🇸 美股强势领涨 · Top 5（ZenoView 新看盘）"
        headline = "剔除反向 ETF 且过滤日均成交额 ≥ $50M 流动性底线，按 Zeno 综合分排序："
        footer = "ZenoView 美股核心池 (SPY基准 · 零未来因子)"

    if not cands:
        return _build_check_error_embed(title, "静态榜单尚未就绪，请稍后重试。", color=0x64748B, footer=footer)

    lq_map: Dict[str, Dict[str, Any]] = {}
    lq_sess = ""
    if mkt_u == "US":
        lq_path = os.path.join(cache_dir or DEFAULT_CACHE_DIR, "live_quotes.json")
        if os.path.exists(lq_path):
            try:
                with open(lq_path, "r", encoding="utf-8") as f:
                    lq_doc = json.load(f)
                lq_map = lq_doc.get("q") if isinstance(lq_doc.get("q"), dict) else {}
                if lq_doc.get("session"):
                    lq_sess = str(lq_doc.get("session")).upper()
            except Exception:
                lq_map = {}

    is_us_ext_top5 = (
        mkt_u == "US"
        and lq_sess in ("PRE_MARKET", "POST_MARKET", "AFTER_HOURS", "OVERNIGHT", "OVERNIGHT_23X5", "MAINTENANCE_PAUSE")
    )
    top5_px_lbl = (
        "盘前" if lq_sess == "PRE_MARKET"
        else ("盘后" if lq_sess in ("POST_MARKET", "AFTER_HOURS")
              else ("夜盘" if lq_sess in ("OVERNIGHT", "OVERNIGHT_23X5") else "现"))
    ) if is_us_ext_top5 else "现"

    rows: List[str] = []
    for idx, it in enumerate(cands[:5], 1):
        sym = str(it.get("symbol") or "--").upper()
        nm = str(it.get("name") or "").strip()
        nm_part = f" {nm}" if (nm and nm.upper() != sym) else ""
        sec = str(it.get("sector") or "")
        lq = lq_map.get(sym) if mkt_u == "US" else None
        lq_p = _opt_float((lq or {}).get("p"))
        lq_ep = _opt_float((lq or {}).get("ep"))
        if is_us_ext_top5 and lq_ep and lq_ep > 0:
            px = lq_ep
            pct = _opt_float((lq or {}).get("ec"))
            if pct is None and lq_p and lq_p > 0:
                pct = ((lq_ep / lq_p) - 1.0) * 100.0
            row_px_lbl = top5_px_lbl
        else:
            px = lq_p or _opt_float(it.get("price"))
            pct = _opt_float((lq or {}).get("c"))
            if pct is None:
                pct = _opt_float(it.get("chg_1d"))
            row_px_lbl = "现"
        px_s = fmt_asset_price(px, sym, it)
        pct_s = f"{pct:+.2f}%" if pct is not None else "--"
        z_s = int(_opt_float(it.get("zeno_score")) or 0)
        tg_s = int(_opt_float(it.get("tightness") or it.get("tight_score")) or 0)
        stg = int(_opt_float(it.get("stage")) or 1)
        sig = it.get("signal")
        sig_part = f" · 🚨 **{sig}**" if sig in ("BUY", "TRIM", "SELL") else ""
        rows.append(
            f"**{idx}. {sym}**{nm_part}（{sec}）{sig_part}\n"
            f"{row_px_lbl} `{px_s}` (`{pct_s}`) ｜ Zeno **{z_s}** · 紧度 {tg_s} · 第{stg}阶段"
        )

    rows.append(f"📊 查看完整筛选榜单：{DEFAULT_WEB_URL}")
    return {
        "title": title,
        "description": _strip_bare_hr(f"💬 {headline}\n\n" + "\n\n".join(rows)),
        "color": 0x10B981,
        "timestamp": now_iso,
        "footer": {"text": footer},
    }


HARD_TECH_TRACK_MAP: Dict[str, Tuple[str, str]] = {
    # 1. 存储 / HBM / NAND / HDD
    "MU": ("存储", "美光科技"),
    "SNDK": ("存储", "闪迪"),
    "WDC": ("存储", "西部数据"),
    "STX": ("存储", "希捷科技"),
    "SKHY": ("存储", "SK海力士"),
    "NTAP": ("存储", "NetApp"),
    "PSTG": ("存储", "Pure Storage"),
    "SIMO": ("存储", "慧荣科技"),
    # 2. 半导体 / CPU / GPU / ASIC
    "NVDA": ("半导体/CPU", "英伟达"),
    "AMD": ("半导体/CPU", "AMD"),
    "INTC": ("半导体/CPU", "英特尔"),
    "ARM": ("半导体/CPU", "ARM"),
    "AVGO": ("半导体/CPU", "博通"),
    "TSM": ("半导体/CPU", "台积电"),
    "QCOM": ("半导体/CPU", "高通"),
    "MRVL": ("半导体/CPU", "迈威尔"),
    "TXN": ("半导体/CPU", "德州仪器"),
    "ADI": ("半导体/CPU", "亚德诺"),
    "NXPI": ("半导体/CPU", "恩智浦"),
    "MCHP": ("半导体/CPU", "微芯科技"),
    "ON": ("半导体/CPU", "安森美"),
    "MPWR": ("半导体/CPU", "芯源系统"),
    "SWKS": ("半导体/CPU", "思佳讯"),
    "GFS": ("半导体/CPU", "格芯"),
    "UMC": ("半导体/CPU", "联电"),
    "LSCC": ("半导体/CPU", "莱迪思"),
    "SLAB": ("半导体/CPU", "芯科科技"),
    "SMTC": ("半导体/CPU", "升特"),
    "TSEM": ("半导体/CPU", "高塔半导体"),
    "RMBS": ("半导体/CPU", "Rambus"),
    "SITM": ("半导体/CPU", "SiTime"),
    "AMKR": ("半导体/CPU", "安靠封装"),
    # 3. 光通信 / 高速互联
    "COHR": ("光通信", "Coherent"),
    "LITE": ("光通信", "Lumentum"),
    "FN": ("光通信", "Fabrinet"),
    "GLW": ("光通信", "康宁"),
    "AAOI": ("光通信", "AOI"),
    "AXTI": ("光通信", "AXTI"),
    "CRDO": ("光通信", "Credo"),
    "ALAB": ("光通信", "Astera Labs"),
    "CIEN": ("光通信", "Ciena"),
    "ANET": ("光通信", "Arista"),
    "VIAV": ("光通信", "Viavi"),
    "IPGP": ("光通信", "IPG光电"),
    "MTSI": ("光通信", "MACOM"),
    "CLS": ("光通信", "Celestica"),
    "JBL": ("光通信", "捷普"),
    # 4. 半导体设备 / 材料
    "ASML": ("半导体设备", "阿斯麦"),
    "AMAT": ("半导体设备", "应用材料"),
    "LRCX": ("半导体设备", "泛林集团"),
    "KLAC": ("半导体设备", "科磊"),
    "TER": ("半导体设备", "泰瑞达"),
    "ENTG": ("半导体设备", "英特格"),
    "ONTO": ("半导体设备", "Onto"),
    "ACLS": ("半导体设备", "Axcelis"),
    "AEHR": ("半导体设备", "Aehr Test"),
    "CAMT": ("半导体设备", "Camtek"),
    "NVMI": ("半导体设备", "Nova"),
    "COHU": ("半导体设备", "Cohu"),
    "ICHR": ("半导体设备", "Ichor"),
    "KLIC": ("半导体设备", "库力索法"),
    "UCTT": ("半导体设备", "超科林"),
    "VECO": ("半导体设备", "维易科"),
    "FORM": ("半导体设备", "FormFactor"),
    "PLAB": ("半导体设备", "Photronics"),
    # 5. 太空 / 商业航天
    "RKLB": ("太空", "Rocket Lab"),
    "ASTS": ("太空", "AST卫星"),
    "LUNR": ("太空", "Intuitive"),
    "SPCX": ("太空", "SpaceX"),
    "FLY": ("太空", "Firefly"),
    "PL": ("太空", "Planet Labs"),
    "IRDM": ("太空", "铱星"),
    "GSAT": ("太空", "全球星"),
    "SATS": ("太空", "EchoStar"),
    "RDW": ("太空", "Redwire"),
    "BKSY": ("太空", "BlackSky"),
    # 6. AI电力 / 能源 (BE / VST 等)
    "BE": ("AI电力", "Bloom Energy"),
    "VST": ("AI电力", "Vistra"),
    "CEG": ("AI电力", "星座能源"),
    "GEV": ("AI电力", "GE Vernova"),
    "OKLO": ("AI电力", "Oklo"),
    "SMR": ("AI电力", "NuScale"),
    "TLN": ("AI电力", "Talen"),
    "NRG": ("AI电力", "NRG能源"),
    "ETN": ("AI电力", "伊顿"),
    "VRT": ("AI电力", "Vertiv"),
    "FPS": ("AI电力", "Forgent"),
    "NNE": ("AI电力", "Nano Nuclear"),
    # 7. 算力云服务 / AI 服务器基建
    "CRWV": ("算力云", "CoreWeave"),
    "NBIS": ("算力云", "Nebius"),
    "APLD": ("算力云", "Applied Digital"),
    "IREN": ("算力云", "Iris Energy"),
    "CIFR": ("算力云", "Cipher"),
    "WULF": ("算力云", "TeraWulf"),
    "CORZ": ("算力云", "Core Scientific"),
    "CLSK": ("算力云", "CleanSpark"),
    "HUT": ("算力云", "Hut 8"),
    "ORCL": ("算力云", "甲骨文"),
    "SMCI": ("算力云", "超微电脑"),
    "DELL": ("算力云", "戴尔科技"),
    "HPE": ("算力云", "慧与科技"),
    "MSFT": ("算力云", "微软"),
    "AMZN": ("算力云", "亚马逊"),
    "GOOGL": ("算力云", "谷歌"),
}

HARD_TECH_MIN_AVG_DVOL_USD = 200_000_000.0
HARD_TECH_MIN_AVG_SHARES = 2_000_000.0
HARD_TECH_RADAR_LIQUID_WHITELIST = frozenset({"BE", "CRWV", "NBIS", "APLD"})


def _fmt_dvol_short(dvol: float) -> str:
    if dvol >= 1e8:
        return f"${dvol / 1e8:.1f}亿"
    if dvol >= 1e6:
        return f"${dvol / 1e6:.0f}M"
    return ""


def _estimate_radar_zeno_score(tk_row: Dict[str, Any]) -> Tuple[int, int, int, str]:
    """针对仅存在于雷达快照中的标的（如 BE/CRWV/NBIS/APLD/SPCX/FLY），用其因果趋势因子推算 1..99 Zeno 代理分。"""
    rs_20d = _opt_float(tk_row.get("rs_20d")) or 0.0
    bias_ma50 = _opt_float(tk_row.get("bias_ma50")) or 0.0
    rsi_14 = _opt_float(tk_row.get("rsi_14")) or 50.0
    is_bull = bool(tk_row.get("is_bull_trend"))
    is_crash = bool(tk_row.get("is_crash_halt"))
    is_cool = bool(tk_row.get("is_cooling_halt"))
    is_broken = bool(tk_row.get("is_broken_bearish"))

    raw = (
        50.0
        + max(-25.0, min(25.0, rs_20d * 1.1))
        + max(-18.0, min(18.0, bias_ma50 * 0.6))
        + max(-10.0, min(10.0, (rsi_14 - 50.0) * 0.4))
    )
    if is_bull:
        raw += 8.0
    if is_crash:
        raw -= 10.0
    elif is_cool or is_broken:
        raw -= 6.0

    zeno_score = int(max(1, min(99, round(raw))))
    rs_proxy = int(max(1, min(99, round(50.0 + rs_20d * 1.8))))
    stage = 2 if is_bull else (4 if (is_crash or is_cool or is_broken or bias_ma50 <= -12.0) else (3 if bias_ma50 < 0 else 1))
    tag = (
        "🚨 暴跌熔断"
        if is_crash
        else ("🧊 大跌冷却" if is_cool else ("⚠️ 空头破位" if is_broken else ("🚀 多头强势" if is_bull else "")))
    )
    return zeno_score, rs_proxy, stage, tag


def build_zenoview_tech_rank_embed_dict(
    store: Optional[ZenoViewStaticStore] = None,
    cache_dir: str = DEFAULT_CACHE_DIR,
    snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """构建 AI 硬科技红黑榜 Embed：严格限定存储/半导体CPU/光通信/设备/太空/AI电力(BE·VST)/算力云，输出最强 Top 5 与最弱 Bottom 5。"""
    st = store or get_static_store(cache_dir=cache_dir)
    now_iso = datetime.now(timezone.utc).isoformat()
    title = "⚡ AI硬科技红黑榜 · 最强 Top 5 vs 最弱 Bottom 5"
    footer = "ZenoView 硬科技雷达 (存储/芯片CPU/光通信/设备/太空/BE·VST电力/算力云 · 零未来因子 · 非投资建议)"

    snap_doc: Dict[str, Any] = dict(snapshot) if isinstance(snapshot, dict) else {}
    if not snap_doc:
        snap_path = os.path.join(cache_dir or DEFAULT_CACHE_DIR, "latest_radar_snapshot.json")
        if os.path.exists(snap_path):
            try:
                with open(snap_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    snap_doc = loaded
            except Exception:
                snap_doc = {}
    radar_tickers = snap_doc.get("tickers") if isinstance(snap_doc.get("tickers"), dict) else {}

    lq_map: Dict[str, Dict[str, Any]] = {}
    lq_sess = str(snap_doc.get("session_code") or "").upper()
    lq_path = os.path.join(cache_dir or DEFAULT_CACHE_DIR, "live_quotes.json")
    if os.path.exists(lq_path):
        try:
            with open(lq_path, "r", encoding="utf-8") as f:
                lq_doc = json.load(f)
            lq_map = lq_doc.get("q") if isinstance(lq_doc.get("q"), dict) else {}
            if lq_doc.get("session"):
                lq_sess = str(lq_doc.get("session")).upper()
        except Exception:
            lq_map = {}

    is_ext_sess = lq_sess in ("PRE_MARKET", "POST_MARKET", "AFTER_HOURS", "OVERNIGHT", "OVERNIGHT_23X5", "MAINTENANCE_PAUSE")
    ext_lbl = (
        "盘前"
        if lq_sess == "PRE_MARKET"
        else ("盘后" if lq_sess in ("POST_MARKET", "AFTER_HOURS") else ("夜盘" if lq_sess in ("OVERNIGHT", "OVERNIGHT_23X5") else "现"))
    )

    us_by_sym: Dict[str, Dict[str, Any]] = {}
    for row in st.get_us_items():
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        if sym in HARD_TECH_TRACK_MAP and str(row.get("asset_type") or "stock") not in ("inverse_etf", "etf"):
            us_by_sym[sym] = row

    candidates: List[Dict[str, Any]] = []
    for sym, (track_lbl, cn_name) in HARD_TECH_TRACK_MAP.items():
        u_row = us_by_sym.get(sym)
        r_row = radar_tickers.get(sym) if isinstance(radar_tickers.get(sym), dict) else None
        if u_row is None and r_row is None:
            continue

        avg_dvol = (_opt_float((u_row or {}).get("avg_dvol_20d")) or 0.0) if u_row is not None else 0.0
        if u_row is not None:
            ref_px = _opt_float(u_row.get("price")) or 0.0
            avg_shares = (avg_dvol / ref_px) if (avg_dvol > 0 and ref_px > 0) else 0.0
            if avg_dvol < HARD_TECH_MIN_AVG_DVOL_USD or avg_shares < HARD_TECH_MIN_AVG_SHARES:
                continue
        else:
            if sym not in HARD_TECH_RADAR_LIQUID_WHITELIST:
                continue

        if u_row is not None:
            zeno_score = int(_opt_float(u_row.get("zeno_score")) or 50)
            rs_rating = int(_opt_float(u_row.get("rs_rating")) or 50)
            stage = int(_opt_float(u_row.get("stage")) or 1)
            chg_1m = _opt_float(u_row.get("chg_1m")) or 0.0
            sig = str(u_row.get("signal") or "").upper()
            risk_tag = f"🚨 {sig}" if sig in ("BUY", "TRIM", "SELL") else ""
            if r_row is not None:
                if bool(r_row.get("is_crash_halt")):
                    zeno_score = min(zeno_score, 32)
                    risk_tag = "🚨 暴跌熔断"
                elif bool(r_row.get("is_cooling_halt")):
                    zeno_score = min(zeno_score, 38)
                    risk_tag = "🧊 大跌冷却"
        else:
            assert r_row is not None
            zeno_score, rs_rating, stage, risk_tag = _estimate_radar_zeno_score(r_row)
            chg_1m = _opt_float(r_row.get("rs_20d")) or 0.0

        lq = lq_map.get(sym) if isinstance(lq_map.get(sym), dict) else {}
        px: Optional[float] = None
        pct: Optional[float] = None
        row_lbl = "现"
        if is_ext_sess:
            ep = _opt_float(lq.get("ep")) or _opt_float((r_row or {}).get("ext_price"))
            base_p = _opt_float(lq.get("p")) or _opt_float((r_row or {}).get("last")) or _opt_float((u_row or {}).get("price"))
            if ep and ep > 0:
                px = ep
                pct = _opt_float(lq.get("ec"))
                if pct is None:
                    pct = _opt_float((r_row or {}).get("ext_pct"))
                if pct is None and base_p and base_p > 0:
                    pct = ((ep / base_p) - 1.0) * 100.0
                row_lbl = str((r_row or {}).get("session_tag") or ext_lbl)
        if px is None:
            px = _opt_float(lq.get("p")) or _opt_float((r_row or {}).get("last")) or _opt_float((r_row or {}).get("price")) or _opt_float((u_row or {}).get("price"))
            pct = _opt_float(lq.get("c"))
            if pct is None:
                pct = _opt_float((r_row or {}).get("pct_change"))
            if pct is None:
                pct = _opt_float((u_row or {}).get("chg_1d"))

        candidates.append(
            {
                "symbol": sym,
                "name": cn_name,
                "track": track_lbl,
                "zeno_score": zeno_score,
                "rs_rating": rs_rating,
                "stage": stage,
                "chg_1m": chg_1m,
                "chg_1d": pct if pct is not None else 0.0,
                "avg_dvol_20d": avg_dvol,
                "price": px,
                "pct": pct,
                "px_lbl": row_lbl,
                "risk_tag": risk_tag,
                "is_crash": bool((r_row or {}).get("is_crash_halt")),
            }
        )

    if len(candidates) < 5:
        return _build_check_error_embed(title, "硬科技赛道静态榜单尚未就绪，请稍后重试。", color=0x64748B, footer=footer)

    strong_pool = [c for c in candidates if not c["is_crash"]] or list(candidates)
    strong_pool.sort(key=lambda x: (-x["zeno_score"], -x["rs_rating"], -x["chg_1m"], -x["avg_dvol_20d"]))
    top5 = strong_pool[:5]
    top_syms = {c["symbol"] for c in top5}

    weak_pool = [c for c in candidates if c["symbol"] not in top_syms]
    weak_pool.sort(key=lambda x: (x["zeno_score"], x["rs_rating"], x["chg_1m"], x["chg_1d"]))
    bottom5 = weak_pool[:5]

    def _fmt_rows(items: List[Dict[str, Any]], is_weak: bool) -> str:
        lines: List[str] = []
        for idx, c in enumerate(items, 1):
            px_s = fmt_asset_price(c["price"], c["symbol"])
            pct_s = f"{c['pct']:+.2f}%" if c["pct"] is not None else "--"
            badge = f" · {c['risk_tag']}" if c["risk_tag"] else ""
            if is_weak and not badge and c["stage"] >= 3:
                badge = f" · 第{c['stage']}阶段弱势"
            dvol_s = _fmt_dvol_short(float(c.get("avg_dvol_20d") or 0.0))
            dvol_part = f" · 均额 {dvol_s}" if dvol_s else ""
            lines.append(
                f"**{idx}. {c['symbol']}** {c['name']} `[{c['track']}]`{badge}\n"
                f"{c['px_lbl']} `{px_s}` (`{pct_s}`) ｜ Zeno **{c['zeno_score']}** · RS {c['rs_rating']} · 第{c['stage']}阶段{dvol_part}"
            )
        return "\n".join(lines)[:1024]

    return {
        "title": title,
        "description": _strip_bare_hr(
            f"📌 覆盖赛道：存储 · 半导体/CPU · 光通信 · 半导体设备 · 太空 · AI电力(BE/VST) · 算力云\n"
            f"💧 流动性门槛：日均成交额 ≥ $2亿 且 日均量 ≥ 200万股（共 {len(candidates)} 只主流核心股）\n"
            f"📊 完整交互图谱：{DEFAULT_WEB_URL}"
        ),
        "color": 0x3B82F6,
        "fields": [
            {"name": "🔥 最强 Top 5 · 领涨核心", "value": _fmt_rows(top5, False), "inline": False},
            {"name": "🗑️ 最弱 Bottom 5 · 破位避雷", "value": _fmt_rows(bottom5, True), "inline": False},
        ],
        "timestamp": now_iso,
        "footer": {"text": footer},
    }


def merge_macro_pulse_into_snapshot(
    snapshot: Optional[Dict[str, Any]],
    macro_pulse: Optional[Dict[str, Any]],
    market_overview: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """将 8789 `/api/macro_pulse` 与 `market_overview.json` 同源合并入 snapshot 副本，供 `/vix` 与 `/temp` 复用。"""
    base: Dict[str, Any] = dict(snapshot) if isinstance(snapshot, dict) else {}
    if isinstance(macro_pulse, dict) and macro_pulse.get("available"):
        for k in ("updated_at_et", "session_code", "session_name", "market_regime", "market_regime_cn", "vix_regime", "market_temperature", "cross_market_liquidity", "broad_selloff"):
            if macro_pulse.get(k) is not None:
                base[k] = macro_pulse[k]
        futs_raw = macro_pulse.get("futures")
        if isinstance(futs_raw, dict):
            mapped_futs = dict(futs_raw)
            if isinstance(futs_raw.get("nq"), dict) and "NQ=F" not in mapped_futs:
                mapped_futs["NQ=F"] = {
                    "last": futs_raw["nq"].get("price") or futs_raw["nq"].get("last"),
                    "pct_chg": futs_raw["nq"].get("pct_chg"),
                    "vwap_diff_pct": futs_raw["nq"].get("vwap_diff_pct"),
                    "status_tag": futs_raw["nq"].get("status_tag") or "24H 期货实时",
                }
            if isinstance(futs_raw.get("es"), dict) and "ES=F" not in mapped_futs:
                mapped_futs["ES=F"] = {
                    "last": futs_raw["es"].get("price") or futs_raw["es"].get("last"),
                    "pct_chg": futs_raw["es"].get("pct_chg"),
                    "vwap_diff_pct": futs_raw["es"].get("vwap_diff_pct"),
                    "status_tag": futs_raw["es"].get("status_tag") or "24H 期货实时",
                }
            base["futures"] = mapped_futs

    if isinstance(market_overview, dict) and isinstance(market_overview.get("regime"), dict):
        base["zenoview_regime"] = market_overview["regime"]

    return base
