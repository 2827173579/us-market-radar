# -*- coding: utf-8 -*-
"""
ZenoView (芝诺视界) — 独立轻量级只读 HTTP 服务 (zenoview_readonly_server.py)

设计目的（适配迪拜 1G RAM + Swap VPS）：
1. 严格只读本地 data_cache/ 中的静态 JSON 文件（live_quotes.json、
   zenoview_dashboard.json、zenoview_rrg.json、zenoview_charts/{SYMBOL}.json），
   静态路径绝不触发上游抓取；
2. 增量提供 Sprint 2 单票按需接口（带 30m 磁盘缓存 + Semaphore(2) 并发锁 + LRU 上限 + 严格超时）：
   - GET/OPTIONS /api/chart?symbol=XXX&tf=1d|5m|65m
   - GET/OPTIONS /api/options_wall?symbol=XXX
   - GET/OPTIONS /api/quote?symbol=XXX
   - GET/OPTIONS /api/live_quotes_v2.json
3. 基于多线程 ThreadingHTTPServer 独立监听 127.0.0.1:8789（严格仅回环地址），
   确保按需抓取绝不阻塞 /live_quotes.json 与 /healthz。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from zenoview_ai_chart_copilot import AiChartCopilotEngine
from zenoview_macro_risk import MacroRiskEngine
from zenoview_masterclass_service import (
    MasterclassService,
    build_default_masterclass_service,
)
from zenoview_ondemand_cache import (
    APAC_WHITELIST_ORDER,
    APAC_WHITELIST_SPECS,
    OnDemandCacheEngine,
    validate_symbol,
)
from zenoview_options_hub import OptionsHubEngine
from zenoview_options_plans import OptionsPlanEngine
from zenoview_premarket_brief import PremarketBriefService

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, "data_cache")
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8789
JWKS_CACHE_TTL_SEC = 6 * 3600
DEFAULT_GUEST_RPM = 120
DEFAULT_AUTH_RPM = 300
DEFAULT_ADMIN_EMAILS = frozenset({"a18669358277@gmail.com"})

# NIST P-256 (secp256r1) 曲线标准参数（纯标准库 ES256 验签，零外部加密库/零内存膨胀）
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_A = (_P256_P - 3) % _P256_P
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_P256_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_P256_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_PKCS1_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64url_decode(seg: str) -> bytes:
    s = str(seg or "").strip()
    pad = (-len(s)) % 4
    if pad:
        s += "=" * pad
    return base64.urlsafe_b64decode(s.encode("ascii"))


def _p256_is_on_curve(pt: Optional[Tuple[int, int]]) -> bool:
    if pt is None:
        return True
    x, y = pt
    if not (0 <= x < _P256_P and 0 <= y < _P256_P):
        return False
    return ((y * y) - (x * x * x + _P256_A * x + _P256_B)) % _P256_P == 0


def _p256_point_add(
    p1: Optional[Tuple[int, int]],
    p2: Optional[Tuple[int, int]],
) -> Optional[Tuple[int, int]]:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P256_P == 0:
            return None
        slope = ((3 * x1 * x1 + _P256_A) * pow((2 * y1) % _P256_P, -1, _P256_P)) % _P256_P
    else:
        slope = ((y2 - y1) * pow((x2 - x1) % _P256_P, -1, _P256_P)) % _P256_P
    rx = (slope * slope - x1 - x2) % _P256_P
    ry = (slope * (x1 - rx) - y1) % _P256_P
    return (rx, ry)


def _p256_scalar_mult(k: int, pt: Tuple[int, int]) -> Optional[Tuple[int, int]]:
    res: Optional[Tuple[int, int]] = None
    addend: Optional[Tuple[int, int]] = pt
    n = int(k)
    while n > 0:
        if n & 1:
            res = _p256_point_add(res, addend)
        addend = _p256_point_add(addend, addend)
        n >>= 1
    return res


def _verify_es256_jwk(signing_input: bytes, sig: bytes, jwk: Dict[str, Any]) -> bool:
    if str(jwk.get("kty") or "").upper() != "EC":
        return False
    if str(jwk.get("crv") or "").upper() != "P-256":
        return False
    if len(sig) != 64:
        return False
    try:
        qx = int.from_bytes(_b64url_decode(str(jwk.get("x") or "")), "big")
        qy = int.from_bytes(_b64url_decode(str(jwk.get("y") or "")), "big")
        q_pt = (qx, qy)
        if not _p256_is_on_curve(q_pt):
            return False
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        if not (1 <= r < _P256_N and 1 <= s < _P256_N):
            return False
        z = int.from_bytes(hashlib.sha256(signing_input).digest(), "big") % _P256_N
        w = pow(s, -1, _P256_N)
        u1 = (z * w) % _P256_N
        u2 = (r * w) % _P256_N
        p1 = _p256_scalar_mult(u1, (_P256_GX, _P256_GY))
        p2 = _p256_scalar_mult(u2, q_pt)
        pt = _p256_point_add(p1, p2)
        if pt is None:
            return False
        return (pt[0] % _P256_N) == r
    except Exception:
        return False


def _verify_rs256_jwk(signing_input: bytes, sig: bytes, jwk: Dict[str, Any]) -> bool:
    if str(jwk.get("kty") or "").upper() != "RSA":
        return False
    try:
        n_bytes = _b64url_decode(str(jwk.get("n") or ""))
        e_bytes = _b64url_decode(str(jwk.get("e") or ""))
        n = int.from_bytes(n_bytes, "big")
        e = int.from_bytes(e_bytes, "big")
        k = (n.bit_length() + 7) // 8
        if len(sig) != k or k < 64:
            return False
        m = pow(int.from_bytes(sig, "big"), e, n)
        em = m.to_bytes(k, "big")
        digest = hashlib.sha256(signing_input).digest()
        t = _PKCS1_SHA256_PREFIX + digest
        ps_len = k - len(t) - 3
        if ps_len < 8:
            return False
        expected = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + t
        return hmac.compare_digest(em, expected)
    except Exception:
        return False


class _SupabaseJwtVerifier:
    """
    无状态 Supabase Auth JWT 验证器（纯标准库，JWKS 仅内存缓存 6 小时，零磁盘写入）：
    - 支持 ES256 (P-256)、RS256 及可选 HS256；
    - 校验 exp（含 30s 时钟偏移容忍）、aud == authenticated 与可选 iss 前缀。
    """

    def __init__(
        self,
        supabase_url: str = "",
        jwt_secret: str = "",
        jwks_ttl_sec: int = JWKS_CACHE_TTL_SEC,
        jwks_fetcher: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
        static_jwks: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.supabase_url = str(supabase_url or "").strip().rstrip("/")
        self.jwt_secret = str(jwt_secret or "").strip()
        self.jwks_ttl_sec = max(60, int(jwks_ttl_sec))
        self._jwks_fetcher = jwks_fetcher
        self._lock = threading.Lock()
        self._keys: List[Dict[str, Any]] = list(static_jwks or [])
        self._keys_fetched_at: float = time.time() if static_jwks is not None else 0.0

    def _default_fetch_jwks(self, jwks_url: str) -> List[Dict[str, Any]]:
        req = urllib.request.Request(jwks_url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
        keys = doc.get("keys") if isinstance(doc, dict) else []
        return [k for k in keys if isinstance(k, dict)]

    def _get_jwks(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        if not self.supabase_url and not self._jwks_fetcher:
            return list(self._keys)
        now_ts = time.time()
        with self._lock:
            if not force_refresh and self._keys and (now_ts - self._keys_fetched_at) < self.jwks_ttl_sec:
                return list(self._keys)
        jwks_url = f"{self.supabase_url}/auth/v1/.well-known/jwks.json" if self.supabase_url else ""
        try:
            fetcher = self._jwks_fetcher or self._default_fetch_jwks
            fetched = fetcher(jwks_url)
            if isinstance(fetched, list) and fetched:
                with self._lock:
                    self._keys = list(fetched)
                    self._keys_fetched_at = time.time()
                    return list(self._keys)
        except Exception:
            pass
        with self._lock:
            return list(self._keys)

    def verify(self, token: str, now_ts: Optional[float] = None) -> Tuple[bool, Optional[Dict[str, Any]]]:
        raw = str(token or "").strip()
        if not raw or raw.count(".") != 2:
            return False, None
        parts = raw.split(".")
        if any(not p for p in parts):
            return False, None
        try:
            header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
            claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
            sig = _b64url_decode(parts[2])
        except Exception:
            return False, None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            return False, None

        alg = str(header.get("alg") or "").upper()
        kid = str(header.get("kid") or "").strip()
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")

        # 1. 基础 Claims 校验
        now_v = float(now_ts) if now_ts is not None else time.time()
        exp = claims.get("exp")
        if not isinstance(exp, (int, float)) or float(exp) <= (now_v - 30.0):
            return False, None

        aud = claims.get("aud")
        aud_ok = False
        if isinstance(aud, str):
            aud_ok = aud == "authenticated"
        elif isinstance(aud, list):
            aud_ok = "authenticated" in [str(x) for x in aud]
        if not aud_ok:
            return False, None

        if self.supabase_url and claims.get("iss"):
            iss = str(claims.get("iss") or "").rstrip("/")
            if not iss.startswith(self.supabase_url):
                return False, None

        # 2. 签名校验
        if alg == "HS256":
            if not self.jwt_secret:
                return False, None
            expected = hmac.new(self.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
            if hmac.compare_digest(expected, sig):
                return True, claims
            return False, None

        if alg in ("ES256", "RS256"):
            for attempt in (0, 1):
                keys = self._get_jwks(force_refresh=(attempt == 1))
                if not keys:
                    continue
                ordered = sorted(keys, key=lambda k: 0 if (kid and k.get("kid") == kid) else 1)
                for jwk in ordered:
                    if alg == "ES256" and _verify_es256_jwk(signing_input, sig, jwk):
                        return True, claims
                    if alg == "RS256" and _verify_rs256_jwk(signing_input, sig, jwk):
                        return True, claims
                # 若未指定 kid 或未知 kid 触发轮换，最多刷新一次 JWKS 重试
                if attempt == 0 and kid and not any(k.get("kid") == kid for k in keys):
                    continue
                break
        return False, None


class _SlidingWindowRateLimiter:
    """线程安全内存滑动窗口限流器（按 IP 计数，自动定期淘汰防止 1G VPS 内存增长）。"""

    def __init__(self, window_sec: float = 60.0, max_keys: int = 2000) -> None:
        self.window_sec = max(1.0, float(window_sec))
        self.max_keys = max(100, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: Dict[str, Deque[float]] = {}
        self._last_sweep: float = time.time()

    def _prune_locked(self, now_ts: float) -> None:
        cutoff = now_ts - self.window_sec
        dead = [ip for ip, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
        for ip in dead:
            self._buckets.pop(ip, None)
        if len(self._buckets) > self.max_keys:
            # 超出硬上限时裁剪最早活跃键，确保内存封顶
            by_last = sorted(self._buckets.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)
            drop_cnt = len(self._buckets) - self.max_keys
            for ip, _ in by_last[:drop_cnt]:
                self._buckets.pop(ip, None)
        self._last_sweep = now_ts

    def allow(self, key: str, limit: int, now_ts: Optional[float] = None) -> Tuple[bool, int, int]:
        now_v = float(now_ts) if now_ts is not None else time.time()
        cutoff = now_v - self.window_sec
        lim = max(1, int(limit))
        with self._lock:
            if (now_v - self._last_sweep) >= self.window_sec or len(self._buckets) > self.max_keys:
                self._prune_locked(now_v)
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= lim:
                retry_after = max(1, int(math.ceil(self.window_sec - (now_v - dq[0]))))
                return False, 0, retry_after
            dq.append(now_v)
            return True, max(0, lim - len(dq)), 0

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_CORS_ORIGINS = frozenset({
    "https://zenoview.app",
    "https://www.zenoview.app",
    "https://silent-darkness-b5fa.a18669358277.workers.dev",
    "https://2827173579.github.io",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
})

CHART_SYMBOL_RE = re.compile(r"^[A-Z0-9.\-^]{1,12}$")

STATIC_OPTIONS_PATHS = frozenset({
    "/live_quotes.json",
    "/zenoview_dashboard.json",
    "/zenoview_rrg.json",
    "/healthz",
    "/api/chart",
    "/api/options_wall",
    "/api/options_hub",
    "/api/options_hub/universe",
    "/api/options_hub/feed",
    "/api/options_hub/plan",
    "/api/quote",
    "/api/ai_prediction",
    "/api/intraday_forecast",
    "/api/apac_watchlist",
    "/api/macro_pulse",
    "/api/live_quotes_v2.json",
    "/api/cn_quotes",
    "/api/ai_chart_plan",
    "/api/admin/ai_whitelist",
    "/api/masterclass/index",
    "/api/masterclass/lesson",
    "/api/hunt_alerts/check",
    "/api/premarket_brief",
})


def _num_or_none(val: Any, digits: int = 2) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, digits)
    except Exception:
        return None


def _build_whitelisted_ai_entry(
    sym: str,
    row: Dict[str, Any],
    tcp_row: Optional[Dict[str, Any]],
    updated_at: str,
    macro_status: str,
    regime_cn: str,
    default_regime: str,
    price_digits: int = 2,
) -> Dict[str, Any]:
    long_tp_pct = _num_or_none(row.get("target_profit_pct"), 1)
    long_sl_pct = _num_or_none(row.get("stop_loss_pct"), 1)
    short_tp_pct = _num_or_none(row.get("short_target_profit_pct"), 1)
    short_sl_pct = _num_or_none(row.get("short_stop_loss_pct"), 1)
    long_rr = round(long_tp_pct / long_sl_pct, 2) if (long_tp_pct and long_sl_pct and long_sl_pct > 0) else None
    short_rr = round(short_tp_pct / short_sl_pct, 2) if (short_tp_pct and short_sl_pct and short_sl_pct > 0) else None

    p15_t5 = _num_or_none(row.get("p15_t5_pct"), 1)
    p15_t15 = _num_or_none(row.get("p15_t15_pct"), 1)
    p85_t15 = _num_or_none(row.get("p85_t15_pct"), 1)
    t15_med: Optional[float] = None
    summary_parts = []
    if p15_t15 is not None and p85_t15 is not None:
        summary_parts.append(f"T+15区间 {p15_t15:+.1f}% ~ {p85_t15:+.1f}%")

    if isinstance(tcp_row, dict):
        proj = tcp_row.get("projection")
        if isinstance(proj, list) and len(proj) > 0 and isinstance(proj[-1], dict):
            t15_med = _num_or_none(proj[-1].get("pct"), 1)
        cws = tcp_row.get("cycle_windows")
        if isinstance(cws, list) and len(cws) > 0 and isinstance(cws[0], dict):
            cw_tag = str(cws[0].get("tag") or "").strip()
            cw_date = str(cws[0].get("date") or "").strip()
            if cw_tag and cw_date:
                summary_parts.append(f"{cw_tag} ({cw_date})")
            elif cw_tag:
                summary_parts.append(cw_tag)

    return {
        "symbol": sym,
        "covered": True,
        "updated_at": updated_at,
        "macro_weather": str(row.get("macro_temp") or macro_status or ""),
        "market_regime": str(row.get("market_regime") or default_regime or ""),
        "market_regime_cn": regime_cn,
        "sector_cn": str(row.get("sector_cn") or ""),
        "sector_rating": str(row.get("sector_rating") or ""),
        "long_win_rate": _num_or_none(row.get("calibrated_win_rate_pct"), 1),
        "short_win_rate": _num_or_none(row.get("calibrated_short_win_rate_pct"), 1),
        "long_target": _num_or_none(row.get("target_profit_price"), price_digits),
        "long_target_pct": long_tp_pct,
        "long_stop": _num_or_none(row.get("stop_loss_price"), price_digits),
        "long_stop_pct": long_sl_pct,
        "long_rr": long_rr,
        "short_target": _num_or_none(row.get("short_target_profit_price"), price_digits),
        "short_target_pct": short_tp_pct,
        "short_stop": _num_or_none(row.get("short_stop_loss_price"), price_digits),
        "short_stop_pct": short_sl_pct,
        "short_rr": short_rr,
        "trend_label": str(row.get("trend_temperature_label") or ""),
        "path_15d": {
            "p15_t5_pct": p15_t5,
            "p15_t15_pct": p15_t15,
            "p85_t15_pct": p85_t15,
            "t15_median_pct": t15_med,
            "summary": " · ".join(summary_parts) if summary_parts else None,
        },
    }


class _AiPredictionsReader:
    """严格只读、按 mtime 轻缓存的公开 AI 校准胜率白名单加载器（绝不导入 LightGBM）。"""

    def __init__(self, file_path: str, extra_file_path: Optional[str] = None) -> None:
        self.file_path = file_path
        self.extra_file_path = extra_file_path
        self._lock = threading.Lock()
        self._mtime_sig: Tuple[float, float] = (-2.0, -2.0)
        self._bytes_by_symbol: Dict[str, bytes] = {}

    def _stat_mtime(self, p: Optional[str]) -> float:
        if not p or not os.path.exists(p):
            return -1.0
        try:
            return float(os.stat(p).st_mtime)
        except OSError:
            return -1.0

    def _ingest_ai_file(self, path: str, compact: Dict[str, bytes], is_apac: bool = False) -> None:
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        kpi = raw.get("kpi") if isinstance(raw.get("kpi"), dict) else {}
        mw = raw.get("macro_weather") if isinstance(raw.get("macro_weather"), dict) else {}
        updated_at = str(kpi.get("sync_time") or mw.get("latest_date") or raw.get("updated_at") or "")
        macro_status = str(mw.get("status") or "")
        regime_cn = str(mw.get("market_regime_cn") or raw.get("market_regime_cn") or "")
        default_regime = str(mw.get("market_regime") or raw.get("market_regime") or "")
        by_ticker = raw.get("by_ticker") if isinstance(raw.get("by_ticker"), dict) else {}
        tcp_all = raw.get("time_cycle_projections") if isinstance(raw.get("time_cycle_projections"), dict) else {}

        from zenoview_ondemand_cache import is_cn_etf_code, normalize_cn_symbol

        for k, row in by_ticker.items():
            if not isinstance(row, dict):
                continue
            raw_k = str(k).strip().upper()
            sym = validate_symbol(raw_k)
            if not sym:
                continue
            digits = 3 if (is_apac and is_cn_etf_code(sym)) else 2
            tcp_row = tcp_all.get(sym) or tcp_all.get(k)
            item = _build_whitelisted_ai_entry(
                sym, row, tcp_row, updated_at, macro_status, regime_cn, default_regime, price_digits=digits
            )
            encoded = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            compact.setdefault(sym, encoded)
            if raw_k and raw_k != sym:
                compact.setdefault(raw_k, encoded)
            cn_norm = normalize_cn_symbol(raw_k) if raw_k.isdigit() else None
            if cn_norm and cn_norm != sym:
                item_cn = dict(item, symbol=cn_norm)
                compact.setdefault(cn_norm, json.dumps(item_cn, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _reload_if_needed(self) -> None:
        m_main = self._stat_mtime(self.file_path)
        m_extra = self._stat_mtime(self.extra_file_path)
        sig = (m_main, m_extra)
        with self._lock:
            if sig == self._mtime_sig:
                return
            compact: Dict[str, bytes] = {}
            if m_main >= 0:
                self._ingest_ai_file(self.file_path, compact, is_apac=False)
            if m_extra >= 0 and self.extra_file_path:
                self._ingest_ai_file(self.extra_file_path, compact, is_apac=True)
            self._mtime_sig = sig
            self._bytes_by_symbol = compact

    def get_bytes(self, raw_symbol: str) -> tuple[int, bytes]:
        sym = validate_symbol(raw_symbol)
        if not sym:
            return 400, b'{"error":"invalid_symbol"}'
        self._reload_if_needed()
        with self._lock:
            hit = self._bytes_by_symbol.get(sym)
        if hit is not None:
            return 200, hit
        return 200, json.dumps({"symbol": sym, "covered": False}, separators=(",", ":")).encode("utf-8")


def _clean_num_list(arr: Any, digits: int = 3) -> List[Optional[float]]:
    if not isinstance(arr, list):
        return []
    return [_num_or_none(v, digits) for v in arr]


def _build_whitelisted_intraday_entry(
    sym: str,
    row: Dict[str, Any],
    root_slots: List[str],
    root_date: str,
    root_updated_et: str,
    spec: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    status = str(row.get("status") or "").strip().lower()
    if status != "ok":
        return None
    raw_slots = row.get("time_slots") if isinstance(row.get("time_slots"), list) else root_slots
    slots = [str(s) for s in raw_slots] if isinstance(raw_slots, list) else []
    p50_pct = _clean_num_list(row.get("p50_pcts"), 3)
    if len(slots) < 10 or len(p50_pct) != len(slots):
        return None

    digits = int((spec or {}).get("decimals") or row.get("decimals") or 2)
    currency = str((spec or {}).get("currency") or ("CNY" if digits == 3 else "PT" if row.get("price_unit") == "pts" else "USD"))

    raw_div = row.get("divergence") if isinstance(row.get("divergence"), dict) else {}
    raw_div_status = str(raw_div.get("status") or "").upper()
    norm_div_status = "IN_CORRIDOR" if raw_div_status == "INSIDE_BAND" else raw_div_status
    divergence = {
        "status": norm_div_status,
        "badge": str(raw_div.get("badge") or ""),
        "color": str(raw_div.get("color") or ""),
        "latest_slot": raw_div.get("latest_slot"),
        "delta_pct": _num_or_none(raw_div.get("delta_pct"), 2),
    }

    out: Dict[str, Any] = {
        "symbol": sym,
        "covered": True,
        "status": "ok",
        "currency": currency,
        "decimals": digits,
        "target_date": str(row.get("forecast_date") or root_date or ""),
        "updated_at_et": root_updated_et,
        "snapshot_locked": bool(row.get("snapshot_locked", False)),
        "lock_window_tag": str(row.get("lock_window_tag") or ""),
        "gap_pct": _num_or_none(row.get("gap_pct"), 2),
        "open_anchor": _num_or_none(row.get("anchor_open"), digits),
        "prev_close": _num_or_none(row.get("prev_close"), digits),
        "pmh": _num_or_none(row.get("pmh"), digits),
        "pml": _num_or_none(row.get("pml"), digits),
        "slots": slots,
        "p25_pct": _clean_num_list(row.get("p25_pcts"), 3),
        "p50_pct": p50_pct,
        "p75_pct": _clean_num_list(row.get("p75_pcts"), 3),
        "p25_prices": _clean_num_list(row.get("p25_prices"), digits),
        "p50_prices": _clean_num_list(row.get("p50_prices"), digits),
        "p75_prices": _clean_num_list(row.get("p75_prices"), digits),
        "actual_pcts": _clean_num_list(row.get("actual_pcts"), 3),
        "actual_prices": _clean_num_list(row.get("actual_prices"), digits),
        "divergence": divergence,
        "summary": str(row.get("summary_text") or row.get("status_message") or ""),
    }
    if row.get("session_tz"):
        out["session_tz"] = str(row.get("session_tz"))
    if row.get("session_label"):
        out["session_label"] = str(row.get("session_label"))
    if row.get("anchor_label"):
        out["anchor_label"] = str(row.get("anchor_label"))
    if row.get("early_window_slot") is not None:
        try:
            out["early_window_slot"] = int(row["early_window_slot"])
        except Exception:
            pass
    if row.get("early_window_label"):
        out["early_window_label"] = str(row.get("early_window_label"))
    return out


class _IntradayForecastReader:
    """严格只读、按 mtime 轻缓存的盘中推演走廊白名单加载器（支持美股 + 亚太 17 标的，绝不加载 parquet）。"""

    def __init__(self, us_file_path: str, apac_file_path: Optional[str] = None) -> None:
        self.us_file_path = us_file_path
        self.apac_file_path = apac_file_path
        self._lock = threading.Lock()
        self._mtimes: tuple[float, float] = (-1.0, -1.0)
        self._bytes_by_symbol: Dict[str, bytes] = {}

    @staticmethod
    def _safe_mtime(path: Optional[str]) -> float:
        if not path or not os.path.exists(path):
            return -1.0
        try:
            return float(os.stat(path).st_mtime)
        except OSError:
            return -1.0

    def _load_source_dict(self, path: Optional[str], compact: Dict[str, bytes], is_apac_file: bool) -> None:
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        root_slots = [str(s) for s in raw.get("time_slots", [])] if isinstance(raw.get("time_slots"), list) else []
        root_date = str(raw.get("forecast_date") or "")
        root_updated_et = str(raw.get("updated_at_et") or raw.get("updated_at_cst") or raw.get("updated_at") or "")
        by_ticker = raw.get("by_ticker") if isinstance(raw.get("by_ticker"), dict) else {}

        for raw_key, row in by_ticker.items():
            if not isinstance(row, dict):
                continue
            raw_u = str(raw_key).strip().upper()
            mapped_sym = "^KS11" if raw_u == "KOSPI" else raw_u
            sym = validate_symbol(mapped_sym)
            if not sym:
                continue
            spec = APAC_WHITELIST_SPECS.get(sym)
            # 非亚太文件中的非白名单符号（如 KORU/非美股测试占位）已在 _build_whitelisted_intraday_entry 按 status=="ok" 过滤
            entry = _build_whitelisted_intraday_entry(
                sym, row, root_slots, root_date, root_updated_et, spec=spec
            )
            if entry is not None and (is_apac_file or sym not in compact):
                compact[sym] = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def _reload_if_needed(self) -> None:
        cur_mtimes = (self._safe_mtime(self.us_file_path), self._safe_mtime(self.apac_file_path))
        with self._lock:
            if cur_mtimes == self._mtimes and self._bytes_by_symbol is not None:
                return
            compact: Dict[str, bytes] = {}
            self._load_source_dict(self.apac_file_path, compact, is_apac_file=True)
            self._load_source_dict(self.us_file_path, compact, is_apac_file=False)
            self._mtimes = cur_mtimes
            self._bytes_by_symbol = compact

    def get_bytes(self, raw_symbol: str) -> tuple[int, bytes]:
        sym = validate_symbol(raw_symbol)
        if not sym:
            return 400, b'{"error":"invalid_symbol"}'
        self._reload_if_needed()
        with self._lock:
            hit = self._bytes_by_symbol.get(sym)
        if hit is not None:
            return 200, hit
        return 200, json.dumps({"symbol": sym, "covered": False}, separators=(",", ":")).encode("utf-8")


class _ApacWatchlistReader:
    """严格只读、按 mtime 轻缓存的亚太 17 标的快照读取器（复用老雷达静态缓存，零上游抓取）。"""

    def __init__(self, cache_root: str) -> None:
        self.apac_cache_path = os.path.join(cache_root, "apac_ashare_cache.json")
        self.live_quotes_path = os.path.join(cache_root, "live_quotes.json")
        self.intraday_path = os.path.join(cache_root, "intraday_path_forecasts.json")
        self._lock = threading.Lock()
        self._mtimes: tuple[float, float, float] = (-1.0, -1.0, -1.0)
        self._cached_bytes: bytes = b'{"updated_at":"","count":0,"items":[]}'

    @staticmethod
    def _safe_mtime(path: str) -> float:
        if not os.path.exists(path):
            return -1.0
        try:
            return float(os.stat(path).st_mtime)
        except OSError:
            return -1.0

    @staticmethod
    def _read_json(path: str) -> Dict[str, Any]:
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_bytes(self) -> tuple[int, bytes]:
        cur = (
            self._safe_mtime(self.apac_cache_path),
            self._safe_mtime(self.live_quotes_path),
            self._safe_mtime(self.intraday_path),
        )
        with self._lock:
            if cur == self._mtimes and self._cached_bytes:
                return 200, self._cached_bytes

            apac_doc = self._read_json(self.apac_cache_path)
            apac_items = apac_doc.get("items") if isinstance(apac_doc.get("items"), dict) else {}
            live_doc = self._read_json(self.live_quotes_path)
            live_q = live_doc.get("q") if isinstance(live_doc.get("q"), dict) else {}
            ip_doc = self._read_json(self.intraday_path)
            ip_bt = ip_doc.get("by_ticker") if isinstance(ip_doc.get("by_ticker"), dict) else {}

            items_out: List[Dict[str, Any]] = []
            for sym in APAC_WHITELIST_ORDER:
                spec = APAC_WHITELIST_SPECS[sym]
                digits = int(spec["decimals"])
                row = apac_items.get(sym) if isinstance(apac_items.get(sym), dict) else {}
                price = _num_or_none(row.get("last") or row.get("price") or row.get("active_price"), digits)
                prev_close = _num_or_none(row.get("prev_close"), digits)
                chg = _num_or_none(row.get("effective_pct") if row.get("effective_pct") is not None else row.get("pct_change"), 2)

                if sym in ("SAMSUNG", "SKHYNIX"):
                    lq_kr = live_q.get(sym) if isinstance(live_q.get(sym), dict) else {}
                    if isinstance(lq_kr, dict):
                        price = _num_or_none(lq_kr.get("p"), digits)
                        chg = _num_or_none(lq_kr.get("c"), 2)
                    kr_ip = ip_bt.get(sym) if isinstance(ip_bt.get(sym), dict) else {}
                    if isinstance(kr_ip, dict):
                        if prev_close is None:
                            prev_close = _num_or_none(kr_ip.get("prev_close"), digits)
                        if price is None:
                            div_kr = kr_ip.get("divergence") if isinstance(kr_ip.get("divergence"), dict) else {}
                            price = _num_or_none(div_kr.get("actual_price") or kr_ip.get("anchor_open"), digits)

                if sym == "^KS11" and price is None:
                    lq_k = live_q.get("KOSPI") or live_q.get("^KS11") or {}
                    if isinstance(lq_k, dict):
                        price = _num_or_none(lq_k.get("p"), digits)
                        chg = _num_or_none(lq_k.get("c"), 2)
                    kr = ip_bt.get("KOSPI") if isinstance(ip_bt.get("KOSPI"), dict) else {}
                    if isinstance(kr, dict):
                        if prev_close is None:
                            prev_close = _num_or_none(kr.get("prev_close"), digits)
                        if price is None:
                            div_k = kr.get("divergence") if isinstance(kr.get("divergence"), dict) else {}
                            price = _num_or_none(div_k.get("actual_price") or kr.get("anchor_open"), digits)

                if chg is None and price is not None and prev_close is not None and prev_close > 0:
                    chg = round(((price / prev_close) - 1.0) * 100.0, 2)

                items_out.append({
                    "symbol": sym,
                    "name": spec["name"],
                    "market": spec["market"],
                    "region": spec["region"],
                    "category": spec["category"],
                    "currency": spec["currency"],
                    "decimals": digits,
                    "price": price,
                    "change_pct": chg,
                    "prev_close": prev_close,
                    "session_label": row.get("session_label") or spec["session_label"],
                })

            payload = {
                "updated_at": str(apac_doc.get("updated_at_cst") or live_doc.get("updated_et") or ""),
                "count": len(items_out),
                "items": items_out,
            }
            self._mtimes = cur
            self._cached_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return 200, self._cached_bytes


class _MacroPulseReader:
    """按文件 mtime 轻缓存 latest_radar_snapshot.json、live_quotes.json 与 vix_regime_cache.json 的公开宏观脉冲与盘中风控。"""

    def __init__(self, json_path_or_cache_root: str) -> None:
        if str(json_path_or_cache_root).endswith(".json"):
            self.json_path = json_path_or_cache_root
            self.cache_root = os.path.dirname(os.path.abspath(json_path_or_cache_root))
        else:
            self.cache_root = os.path.abspath(json_path_or_cache_root)
            self.json_path = os.path.join(self.cache_root, "latest_radar_snapshot.json")
        self.live_quotes_path = os.path.join(self.cache_root, "live_quotes.json")
        self.vix_cache_path = os.path.join(self.cache_root, "vix_regime_cache.json")
        self._risk_engine = MacroRiskEngine(self.cache_root)
        self._lock = threading.Lock()
        self._mtimes: tuple[float, float, float] = (-1.0, -1.0, -1.0)
        self._snap_mtime: float = -1.0
        self._snap_doc: Dict[str, Any] = {}
        self._live_mtime: float = -1.0
        self._live_doc: Dict[str, Any] = {}
        self._vix_mtime: float = -1.0
        self._vix_doc: Dict[str, Any] = {}
        self._cached_bytes: bytes = b""

    @staticmethod
    def _safe_mtime(path: str) -> float:
        try:
            return float(os.path.getmtime(path))
        except OSError:
            return -1.0

    @staticmethod
    def _read_json_safe(path: str) -> Dict[str, Any]:
        if not path or not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def get_bytes(self) -> tuple[int, bytes]:
        snap_mtime = self._safe_mtime(self.json_path)
        live_mtime = self._safe_mtime(self.live_quotes_path)
        vix_mtime = self._safe_mtime(self.vix_cache_path)
        cur_mtimes = (snap_mtime, live_mtime, vix_mtime)

        with self._lock:
            if snap_mtime > 0 and cur_mtimes == self._mtimes and self._cached_bytes:
                return 200, self._cached_bytes

            if snap_mtime <= 0:
                body = json.dumps({"available": False}, separators=(",", ":")).encode("utf-8")
                self._mtimes = cur_mtimes
                self._snap_mtime = -1.0
                self._snap_doc = {}
                self._cached_bytes = body
                return 200, body

            if snap_mtime != self._snap_mtime:
                snap_loaded = self._read_json_safe(self.json_path)
                if not snap_loaded:
                    return 200, self._cached_bytes or b'{"available":false}'
                self._snap_doc = snap_loaded
                self._snap_mtime = snap_mtime

            if live_mtime != self._live_mtime:
                self._live_doc = self._read_json_safe(self.live_quotes_path) if live_mtime > 0 else {}
                self._live_mtime = live_mtime

            if vix_mtime != self._vix_mtime:
                self._vix_doc = self._read_json_safe(self.vix_cache_path) if vix_mtime > 0 else {}
                self._vix_mtime = vix_mtime

            doc = self._snap_doc
            vix_raw = doc.get("vix_regime") if isinstance(doc.get("vix_regime"), dict) else {}
            if not vix_raw and self._vix_doc:
                vix_raw = self._vix_doc
            mt_raw = doc.get("market_temperature") if isinstance(doc.get("market_temperature"), dict) else {}
            fut_raw = doc.get("futures") if isinstance(doc.get("futures"), dict) else {}
            liq_raw = doc.get("cross_market_liquidity") if isinstance(doc.get("cross_market_liquidity"), dict) else {}

            def _pick_future(key: str, default_code: str, default_name: str) -> Optional[Dict[str, Any]]:
                item = fut_raw.get(key)
                if not isinstance(item, dict):
                    return None
                return {
                    "symbol": str(item.get("symbol") or key),
                    "code": str(item.get("code") or default_code),
                    "short_name": str(item.get("short_name") or default_name),
                    "last": _num_or_none(item.get("last"), 2),
                    "pct_chg": _num_or_none(item.get("pct_chg"), 2),
                    "vwap_diff_pct": _num_or_none(
                        item.get("vwap_diff_pct") if item.get("vwap_diff_pct") is not None else item.get("vwap_24h_diff_pct"),
                        2,
                    ),
                    "status_tag": str(item.get("status_tag") or ""),
                }

            payload: Dict[str, Any] = {
                "available": True,
                "updated_at_et": str(self._live_doc.get("updated_et") or doc.get("updated_at_et") or fut_raw.get("updated_at_et") or ""),
                "session_code": str(self._live_doc.get("session") or doc.get("session_code") or ""),
                "session_name": str(doc.get("session_name") or ""),
                "market_regime": str(doc.get("market_regime") or ""),
                "market_regime_cn": str(doc.get("market_regime_cn") or ""),
                "breadth_ma20_pct": _num_or_none(doc.get("breadth_ma20_pct"), 1),
                "vix_regime": {
                    "vix_spot": _num_or_none(vix_raw.get("vix_spot"), 2),
                    "vix_pct": _num_or_none(vix_raw.get("vix_pct"), 2),
                    "vxn_spot": _num_or_none(vix_raw.get("vxn_spot"), 2),
                    "vxn_pct": _num_or_none(vix_raw.get("vxn_pct"), 2),
                    "vxn_vix_spread": _num_or_none(vix_raw.get("vxn_vix_spread"), 2),
                    "vix3m_spot": _num_or_none(vix_raw.get("vix3m_spot"), 2),
                    "vix_term_ratio": _num_or_none(vix_raw.get("vix_term_ratio"), 3),
                    "term_structure_state": str(vix_raw.get("term_structure_state") or ""),
                    "term_structure_cn": str(vix_raw.get("term_structure_cn") or ""),
                    "vvix_spot": _num_or_none(vix_raw.get("vvix_spot"), 2),
                    "tnx_yield": _num_or_none(vix_raw.get("tnx_yield"), 2),
                    "vix_10d_peak": _num_or_none(vix_raw.get("vix_10d_peak"), 2),
                    "vix_drawdown_from_peak_pct": _num_or_none(vix_raw.get("vix_drawdown_from_peak_pct"), 1),
                    "tech_fear_label": str(vix_raw.get("tech_fear_label") or ""),
                    "pill_text": str(vix_raw.get("pill_text") or ""),
                    "summary_cn": str(vix_raw.get("summary_cn") or ""),
                    "advice_cn": str(vix_raw.get("advice_cn") or ""),
                    "vix_state": str(vix_raw.get("vix_state") or ""),
                    "vix_hard_brake": bool(vix_raw.get("vix_hard_brake", False)),
                    "degraded": bool(vix_raw.get("degraded", False)),
                },
                "market_temperature": {
                    "excluded_btc": bool(mt_raw.get("excluded_btc", True)),
                    "pure_us_equity_count": int(mt_raw.get("pure_us_equity_count") or 0),
                    "source_tag": str(mt_raw.get("source_tag") or ""),
                    "headline_cn": str(mt_raw.get("headline_cn") or ""),
                    "macro_bubble_score": _num_or_none(mt_raw.get("macro_bubble_score"), 1),
                    "macro_bubble_tier": str(mt_raw.get("macro_bubble_tier") or ""),
                    "macro_bubble_color": str(mt_raw.get("macro_bubble_color") or "neutral"),
                    "intraday_bubble_score": _num_or_none(mt_raw.get("intraday_bubble_score"), 1),
                    "intraday_bubble_tier": str(mt_raw.get("intraday_bubble_tier") or ""),
                    "intraday_bubble_color": str(mt_raw.get("intraday_bubble_color") or "neutral"),
                    "intraday_bubble_note": str(mt_raw.get("intraday_bubble_note") or ""),
                    "macro_bottom_score": _num_or_none(mt_raw.get("macro_bottom_score"), 1),
                    "macro_bottom_tier": str(mt_raw.get("macro_bottom_tier") or ""),
                    "macro_bottom_color": str(mt_raw.get("macro_bottom_color") or "neutral"),
                    "intraday_bottom_score": _num_or_none(mt_raw.get("intraday_bottom_score"), 1),
                    "intraday_bottom_tier": str(mt_raw.get("intraday_bottom_tier") or ""),
                    "intraday_bottom_color": str(mt_raw.get("intraday_bottom_color") or "neutral"),
                    "intraday_dip_note": str(mt_raw.get("intraday_dip_note") or ""),
                    "vix_backwardation_active": bool(mt_raw.get("vix_backwardation_active", False)),
                },
                "futures": {
                    "nq": _pick_future("NQ=F", "NQ", "纳指100期货"),
                    "es": _pick_future("ES=F", "ES", "标普500期货"),
                },
                "cross_market_liquidity": {
                    "hyg_ief_ratio": _num_or_none(liq_raw.get("hyg_ief_ratio"), 4),
                    "hyg_ief_1d_pct": _num_or_none(liq_raw.get("hyg_ief_1d_pct"), 2),
                    "hyg_ief_5d_pct": _num_or_none(liq_raw.get("hyg_ief_5d_pct"), 2),
                    "dxy_spot": _num_or_none(liq_raw.get("dxy_spot"), 2),
                    "dxy_1d_pct": _num_or_none(liq_raw.get("dxy_1d_pct"), 2),
                    "dxy_5d_pct": _num_or_none(liq_raw.get("dxy_5d_pct"), 2),
                    "usdjpy_spot": _num_or_none(liq_raw.get("usdjpy_spot"), 2),
                    "usdjpy_1d_pct": _num_or_none(liq_raw.get("usdjpy_1d_pct"), 2),
                    "usdjpy_5d_pct": _num_or_none(liq_raw.get("usdjpy_5d_pct"), 2),
                    "stress_level": str(liq_raw.get("stress_level") or "calm"),
                    "stress_flags": [str(x) for x in (liq_raw.get("stress_flags") or [])],
                    "badge_cn": str(liq_raw.get("badge_cn") or ""),
                    "summary_cn": str(liq_raw.get("summary_cn") or ""),
                    "degraded": bool(liq_raw.get("degraded", False)),
                },
            }

            try:
                risk_out = self._risk_engine.compute(
                    snap_doc=doc,
                    live_doc=self._live_doc,
                    vix_doc=self._vix_doc,
                )
                payload["defensive_factor"] = risk_out.get("defensive_factor")
                payload["broad_selloff"] = risk_out.get("broad_selloff")
            except Exception:
                pass

            self._mtimes = cur_mtimes
            self._cached_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return 200, self._cached_bytes


def create_zenoview_readonly_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    cache_dir: str = DEFAULT_CACHE_DIR,
    allowed_origins: Optional[Set[str]] = None,
    ondemand_engine: Optional[OnDemandCacheEngine] = None,
    auth_required: Optional[bool] = None,
    supabase_url: Optional[str] = None,
    jwt_secret: Optional[str] = None,
    jwt_verifier: Optional[_SupabaseJwtVerifier] = None,
    guest_rpm: Optional[int] = None,
    auth_rpm: Optional[int] = None,
    ai_copilot_engine: Optional[AiChartCopilotEngine] = None,
    masterclass_service: Optional[MasterclassService] = None,
    options_hub_engine: Optional[OptionsHubEngine] = None,
    options_plan_engine: Optional[OptionsPlanEngine] = None,
    enable_options_scanner: bool = False,
    admin_emails: Optional[Iterable[str]] = None,
) -> ThreadingHTTPServer:
    norm_host = str(host or "").strip().lower()
    if norm_host not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"zenoview_readonly_server must bind strictly to loopback, got '{host}'")

    cors_set = frozenset(allowed_origins) if allowed_origins is not None else ALLOWED_CORS_ORIGINS
    cache_root = os.path.realpath(cache_dir)
    charts_root = os.path.realpath(os.path.join(cache_root, "zenoview_charts"))
    eff_max_concurrent = max(1, min(16, int(os.environ.get("ZENOVIEW_MAX_CONCURRENT_FETCH") or 2)))
    eff_sem_wait = max(1.0, min(30.0, float(os.environ.get("ZENOVIEW_SEMAPHORE_WAIT_SEC") or 4.0)))
    eff_ai_conc = max(1, min(8, int(os.environ.get("ZENOVIEW_AI_MAX_CONCURRENCY") or 4)))
    engine = ondemand_engine or OnDemandCacheEngine(
        cache_dir=cache_root,
        max_concurrent_fetch=eff_max_concurrent,
        semaphore_wait_sec=eff_sem_wait,
    )
    ai_reader = _AiPredictionsReader(
        os.path.join(cache_root, "latest_ai_predictions.json"),
        os.path.join(cache_root, "apac_ml_predictions.json"),
    )
    intraday_reader = _IntradayForecastReader(
        os.path.join(cache_root, "intraday_path_forecasts.json"),
        os.path.join(cache_root, "apac_intraday_path_forecasts.json"),
    )
    apac_reader = _ApacWatchlistReader(cache_root)
    macro_reader = _MacroPulseReader(cache_root)
    ai_copilot = ai_copilot_engine or AiChartCopilotEngine(cache_dir=cache_root, max_concurrency=eff_ai_conc)
    options_hub = options_hub_engine or OptionsHubEngine(cache_dir=cache_root)
    options_plans = options_plan_engine or OptionsPlanEngine(
        hub_engine=options_hub,
        cache_dir=cache_root,
        enable_background_scanner=enable_options_scanner,
    )

    def _brief_chart_fetcher(sym_b: str, tf_b: str, ext_b: bool) -> Optional[Dict[str, Any]]:
        try:
            st_b, raw_b = (
                engine.get_chart_bytes(sym_b, tf_b, extended=ext_b)
                if ext_b
                else engine.get_chart_bytes(sym_b, tf_b)
            )
            if st_b != 200:
                return None
            return json.loads(raw_b.decode("utf-8"))
        except Exception:
            return None

    premarket_brief_svc = PremarketBriefService(
        cache_dir=cache_root,
        chart_fetcher=_brief_chart_fetcher,
    )

    eff_auth_required = (
        bool(auth_required)
        if auth_required is not None
        else os.environ.get("ZENOVIEW_AUTH_REQUIRED", "0").strip().lower() in ("1", "true", "yes", "on")
    )
    eff_supabase_url = (
        str(supabase_url).strip().rstrip("/")
        if supabase_url is not None
        else os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    )
    eff_jwt_secret = (
        str(jwt_secret).strip()
        if jwt_secret is not None
        else os.environ.get("SUPABASE_JWT_SECRET", "").strip()
    )
    masterclass_svc = masterclass_service or build_default_masterclass_service(
        base_dir=BASE_DIR,
        supabase_url=eff_supabase_url,
    )
    verifier = jwt_verifier or _SupabaseJwtVerifier(
        supabase_url=eff_supabase_url,
        jwt_secret=eff_jwt_secret,
    )
    eff_guest_rpm = max(1, int(guest_rpm if guest_rpm is not None else (os.environ.get("ZENOVIEW_GUEST_RPM") or DEFAULT_GUEST_RPM)))
    eff_auth_rpm = max(1, int(auth_rpm if auth_rpm is not None else (os.environ.get("ZENOVIEW_AUTH_RPM") or DEFAULT_AUTH_RPM)))
    env_admin = [
        e.strip().lower()
        for e in str(os.environ.get("ZENOVIEW_ADMIN_EMAILS") or "").split(",")
        if e.strip()
    ]
    eff_admin_emails = frozenset(
        ([str(e).strip().lower() for e in admin_emails if str(e).strip()] if admin_emails is not None else [])
        or env_admin
        or DEFAULT_ADMIN_EMAILS
    )
    rate_limiter = _SlidingWindowRateLimiter(window_sec=60.0, max_keys=2000)

    def _extract_email(claims_obj: Optional[Dict[str, Any]]) -> str:
        if not isinstance(claims_obj, dict):
            return ""
        um = claims_obj.get("user_metadata") if isinstance(claims_obj.get("user_metadata"), dict) else {}
        return str(claims_obj.get("email") or um.get("email") or "").strip().lower()

    class _ZenoReadOnlyHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _is_local_internal_request(self) -> bool:
            peer_ip = str(self.client_address[0] or "").strip() if self.client_address else ""
            cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
            return (peer_ip in ("127.0.0.1", "::1")) and (not cf_ip)

        def _require_admin(self, pre_claims: Optional[Dict[str, Any]] = None) -> Tuple[bool, int, bytes]:
            if self._is_local_internal_request():
                return True, 200, b""
            auth_h = str(self.headers.get("Authorization") or "").strip()
            claims_obj = pre_claims
            ok_tok = bool(claims_obj)
            if not ok_tok and auth_h.lower().startswith("bearer "):
                tok = auth_h[7:].strip()
                if tok:
                    ok_tok, claims_obj = verifier.verify(tok)
            if not ok_tok or not isinstance(claims_obj, dict):
                return (
                    False,
                    401,
                    json.dumps(
                        {"error": "login_required", "message": "请先登录管理员账号"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
            em = _extract_email(claims_obj)
            if not em or em not in eff_admin_emails:
                return (
                    False,
                    403,
                    json.dumps(
                        {"error": "forbidden", "message": "仅管理员账号可操作"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
            return True, 200, b""

        def _client_ip(self) -> str:
            cf_ip = str(self.headers.get("CF-Connecting-IP") or "").strip()
            if cf_ip:
                return cf_ip
            xff = str(self.headers.get("X-Forwarded-For") or "").strip()
            if xff:
                return xff.split(",")[0].strip()
            return str(self.client_address[0] or "") if self.client_address else "unknown"

        def _send_cors(self) -> None:
            origin = str(self.headers.get("Origin") or "").strip()
            self.send_header("Vary", "Origin")
            if origin and origin in cors_set:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Accept, Authorization, Content-Type")
                self.send_header("Access-Control-Max-Age", "600")

        def _send_json_bytes(
            self,
            status: int,
            body: bytes,
            extra_headers: Optional[Dict[str, str]] = None,
        ) -> None:
            self.send_response(status)
            self._send_cors()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_binary_bytes(
            self,
            status: int,
            content_type: str,
            body: bytes,
            cache_control: str = "no-store, no-cache, must-revalidate, max-age=0",
        ) -> None:
            self.send_response(status)
            self._send_cors()
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            path_only = urlparse(self.path).path
            is_chart = path_only.startswith("/zenoview_chart/") and path_only.endswith(".json")
            is_mc_asset = path_only.startswith("/api/masterclass/asset/")
            if path_only not in STATIC_OPTIONS_PATHS and not is_chart and not is_mc_asset:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(204)
            self._send_cors()
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path_only = parsed.path
            qs = parse_qs(parsed.query)

            # /healthz 永久免鉴权免限流直通
            if path_only == "/healthz":
                payload = json.dumps(
                    {
                        "ok": True,
                        "service": "zenoview_readonly_server",
                        "auth_required": eff_auth_required,
                        "has_supabase_jwks_url": bool(eff_supabase_url),
                        "has_dashboard": os.path.exists(os.path.join(cache_root, "zenoview_dashboard.json")),
                        "has_rrg": os.path.exists(os.path.join(cache_root, "zenoview_rrg.json")),
                        "has_live_quotes": os.path.exists(os.path.join(cache_root, "live_quotes.json")),
                        "has_ai_predictions": os.path.exists(os.path.join(cache_root, "latest_ai_predictions.json")),
                        "has_intraday_forecasts": os.path.exists(os.path.join(cache_root, "intraday_path_forecasts.json")),
                        "has_apac_cache": os.path.exists(os.path.join(cache_root, "apac_ashare_cache.json")),
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                self._send_json_bytes(200, payload)
                return

            # 本机回环请求（Discord /def 与主雷达）永久免鉴权免限流（/api/masterclass/* 仍强制验签与白名单）
            req_claims: Optional[Dict[str, Any]] = None
            req_token = ""
            auth_header = str(self.headers.get("Authorization") or "").strip()
            if auth_header.lower().startswith("bearer "):
                req_token = auth_header[7:].strip()

            if not self._is_local_internal_request():
                is_authenticated = False
                if req_token:
                    is_authenticated, req_claims = verifier.verify(req_token)

                if eff_auth_required and not is_authenticated:
                    self._send_json_bytes(
                        401,
                        json.dumps(
                            {"error": "unauthorized", "message": "请先登录 ZenoView 账号"},
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8"),
                    )
                    return

                client_ip = self._client_ip()
                rpm_limit = eff_auth_rpm if is_authenticated else eff_guest_rpm
                allowed, _rem, retry_after = rate_limiter.allow(
                    f"{'u' if is_authenticated else 'g'}:{client_ip}",
                    limit=rpm_limit,
                )
                if not allowed:
                    self._send_json_bytes(
                        429,
                        json.dumps(
                            {
                                "error": "rate_limited",
                                "message": "请求过于频繁，请稍后再试",
                                "retry_after": retry_after,
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8"),
                        extra_headers={"Retry-After": str(retry_after)},
                    )
                    return

            static_map = {
                "/live_quotes.json": "live_quotes.json",
                "/zenoview_dashboard.json": "zenoview_dashboard.json",
                "/zenoview_rrg.json": "zenoview_rrg.json",
            }
            if path_only in static_map:
                fpath = os.path.join(cache_root, static_map[path_only])
                if os.path.exists(fpath):
                    with open(fpath, "rb") as f:
                        self._send_json_bytes(200, f.read())
                else:
                    self._send_json_bytes(404, b'{"error":"snapshot not found"}')
                return

            if path_only.startswith("/zenoview_chart/") and path_only.endswith(".json"):
                raw_sym = unquote(path_only[len("/zenoview_chart/") : -len(".json")])
                if (
                    ".." in raw_sym
                    or "/" in raw_sym
                    or "\\" in raw_sym
                    or not CHART_SYMBOL_RE.match(raw_sym)
                ):
                    self._send_json_bytes(400, b'{"error":"invalid chart symbol"}')
                    return
                cand = os.path.realpath(os.path.join(charts_root, f"{raw_sym}.json"))
                if not cand.startswith(charts_root + os.sep) or not os.path.exists(cand):
                    self._send_json_bytes(404, b'{"error":"chart not found"}')
                    return
                with open(cand, "rb") as f:
                    self._send_json_bytes(200, f.read())
                return

            if path_only == "/api/chart":
                sym = (qs.get("symbol") or [""])[0]
                tf = (qs.get("tf") or ["1d"])[0]
                ext_raw = (qs.get("ext") or [""])[0].strip().lower()
                extended = ext_raw in ("1", "true", "yes", "on")
                if extended:
                    try:
                        status, body = engine.get_chart_bytes(sym, tf, extended=True)
                    except TypeError:
                        status, body = engine.get_chart_bytes(sym, tf)
                else:
                    status, body = engine.get_chart_bytes(sym, tf)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/options_wall":
                sym = (qs.get("symbol") or [""])[0]
                status, body = engine.get_options_wall_bytes(sym)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/options_hub/universe":
                status, body = options_hub.get_universe_bytes()
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/options_hub":
                sym = (qs.get("symbol") or [""])[0]
                exp = (qs.get("expiry") or [""])[0]
                mode_q = (qs.get("mode") or ["single"])[0]
                status, body = options_hub.get_options_hub_bytes(symbol=sym, expiry=exp, mode=mode_q)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/options_hub/feed":
                status, body = options_plans.get_feed_bytes()
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/options_hub/plan":
                sym = (qs.get("symbol") or [""])[0]
                status, body = options_plans.get_plan_bytes(symbol=sym)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/quote":
                sym = (qs.get("symbol") or [""])[0]
                status, body = engine.get_quote_bytes(sym)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/premarket_brief":
                force_raw = str((qs.get("refresh") or [""])[0] or "").strip().lower()
                force_flag = force_raw in ("1", "true", "yes")
                status, body = premarket_brief_svc.get_brief_bytes(force=force_flag)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/hunt_alerts/check":
                raw_syms = (qs.get("symbols") or [""])[0]
                tf_q = str((qs.get("tf") or ["15m"])[0] or "15m").strip().lower()
                if tf_q not in ("5m", "15m", "65m", "4h", "1d"):
                    tf_q = "15m"
                sym_list: List[str] = []
                for part in raw_syms.split(","):
                    s_clean = part.strip().upper()
                    if s_clean and CHART_SYMBOL_RE.match(s_clean) and s_clean not in sym_list:
                        sym_list.append(s_clean)
                    if len(sym_list) >= 10:
                        break
                items_out: List[Dict[str, Any]] = []
                for sym_item in sym_list:
                    try:
                        st_code, raw_b = engine.get_chart_bytes(sym_item, tf_q)
                        if st_code != 200:
                            continue
                        doc = json.loads(raw_b.decode("utf-8"))
                        bars = doc.get("bars") or []
                        sr = doc.get("sr_ladder")
                        if not bars or not isinstance(sr, dict):
                            continue
                        price = _num_or_none(bars[-1].get("close"), 4)
                        if price is None or price <= 0:
                            continue
                        hz = sr.get("hunt_zone")
                        shz = sr.get("short_hunt_zone")
                        r1_v = _num_or_none(sr.get("r1"), 4)
                        s1_v = _num_or_none(sr.get("s1"), 4)
                        buf_p = float(sr.get("buffer_pct") or 0.8)
                        if not (isinstance(shz, list) and len(shz) == 2) and r1_v is not None:
                            shz = [r1_v, round(r1_v * (1.0 + buf_p / 100.0), 4)]
                        in_long = False
                        long_dist_pct = None
                        if isinstance(hz, list) and len(hz) == 2:
                            lo, hi = float(hz[0]), float(hz[1])
                            if lo <= price <= hi:
                                in_long = True
                                long_dist_pct = 0.0
                            else:
                                edge = hi if price > hi else lo
                                long_dist_pct = round(abs(price - edge) / price * 100.0, 2)
                                if long_dist_pct <= 0.25:
                                    in_long = True
                        in_short = False
                        short_dist_pct = None
                        if isinstance(shz, list) and len(shz) == 2:
                            slo, shi = float(shz[0]), float(shz[1])
                            if slo <= price <= shi:
                                in_short = True
                                short_dist_pct = 0.0
                            else:
                                edge = slo if price < slo else shi
                                short_dist_pct = round(abs(price - edge) / price * 100.0, 2)
                                if short_dist_pct <= 0.25:
                                    in_short = True
                        confs = doc.get("sr_confluence") if isinstance(doc.get("sr_confluence"), list) else []
                        alerts_for_sym: List[Dict[str, Any]] = []
                        if in_long and isinstance(hz, list) and len(hz) == 2:
                            alerts_for_sym.append({
                                "kind": "long_hunt",
                                "side": "long",
                                "symbol": sym_item,
                                "tf": tf_q,
                                "price": price,
                                "zone": [hz[0], hz[1]],
                                "sl": sr.get("sl"),
                                "title": f"{sym_item} 触及做多猎杀区 ({tf_q})",
                                "detail": f"现价 {price} 已进入 S1 猎杀带 {hz[0]}–{hz[1]}（防守 SL {sr.get('sl')}）",
                            })
                        if in_short and isinstance(shz, list) and len(shz) == 2:
                            alerts_for_sym.append({
                                "kind": "short_hunt",
                                "side": "short",
                                "symbol": sym_item,
                                "tf": tf_q,
                                "price": price,
                                "zone": [shz[0], shz[1]],
                                "sl": sr.get("short_sl"),
                                "title": f"{sym_item} 触及做空猎杀区 ({tf_q})",
                                "detail": f"现价 {price} 已进入 R1 做空猎杀带 {shz[0]}–{shz[1]}（空头止损 {sr.get('short_sl')}）",
                            })
                        for cf in confs:
                            if isinstance(cf, dict) and cf.get("price_in_or_near"):
                                c_side = str(cf.get("side") or "support")
                                side_cn = "支撑共振" if c_side == "support" else "压力共振"
                                cz = cf.get("zone") or []
                                alerts_for_sym.append({
                                    "kind": f"confluence_{c_side}",
                                    "side": "long" if c_side == "support" else "short",
                                    "symbol": sym_item,
                                    "tf": tf_q,
                                    "price": price,
                                    "zone": cz,
                                    "title": f"{sym_item} 日K×{tf_q} {side_cn}",
                                    "detail": f"{cf.get('daily_key')} ({cf.get('daily_level')}) 与 {tf_q} {cf.get('intraday_key')} ({cf.get('intraday_level')}) 重合，现价 {price}",
                                })
                        items_out.append({
                            "symbol": sym_item,
                            "tf": tf_q,
                            "price": price,
                            "in_long_hunt": in_long,
                            "long_dist_pct": long_dist_pct,
                            "in_short_hunt": in_short,
                            "short_dist_pct": short_dist_pct,
                            "hunt_zone": hz,
                            "short_hunt_zone": shz,
                            "sr_confluence": confs,
                            "alerts": alerts_for_sym,
                        })
                    except Exception:
                        continue
                resp_body = json.dumps(
                    {
                        "ok": True,
                        "tf": tf_q,
                        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        "items": items_out,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_json_bytes(200, resp_body)
                return

            if path_only == "/api/ai_prediction":
                sym = (qs.get("symbol") or [""])[0]
                status, body = ai_reader.get_bytes(sym)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/intraday_forecast":
                sym = (qs.get("symbol") or [""])[0]
                status, body = intraday_reader.get_bytes(sym)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/apac_watchlist":
                status, body = apac_reader.get_bytes()
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/macro_pulse":
                status, body = macro_reader.get_bytes()
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/live_quotes_v2.json":
                status, body = engine.get_live_quotes_v2_bytes()
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/cn_quotes":
                syms = (qs.get("symbols") or [""])[0]
                status, body = engine.get_cn_quotes_bytes(syms)
                self._send_json_bytes(status, body)
                return

            if path_only == "/api/admin/ai_whitelist":
                ok_adm, st_code, err_bytes = self._require_admin(req_claims)
                if not ok_adm:
                    self._send_json_bytes(st_code, err_bytes)
                    return
                snap = ai_copilot.get_whitelist_snapshot()
                self._send_json_bytes(200, json.dumps(snap, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                return

            if path_only.startswith("/api/masterclass/"):
                mc_claims = req_claims
                if mc_claims is None and req_token:
                    ok_mc, parsed_claims = verifier.verify(req_token)
                    mc_claims = parsed_claims if ok_mc else None
                mc_meta = (
                    mc_claims.get("user_metadata")
                    if isinstance(mc_claims, dict) and isinstance(mc_claims.get("user_metadata"), dict)
                    else {}
                )
                mc_email = (
                    str(mc_claims.get("email") or mc_meta.get("email") or "").strip().lower()
                    if isinstance(mc_claims, dict)
                    else ""
                )
                if path_only == "/api/masterclass/index":
                    status, body = masterclass_svc.get_index_bytes(mc_email, req_token)
                    self._send_json_bytes(status, body)
                    return
                if path_only == "/api/masterclass/lesson":
                    slug = (qs.get("slug") or [""])[0]
                    status, body = masterclass_svc.get_lesson_bytes(slug, mc_email, req_token)
                    self._send_json_bytes(status, body)
                    return
                if path_only.startswith("/api/masterclass/asset/"):
                    fname = unquote(path_only[len("/api/masterclass/asset/") :])
                    exp_s = (qs.get("exp") or [""])[0]
                    sig_s = (qs.get("sig") or [""])[0]
                    status, ctype, raw_bytes = masterclass_svc.get_asset_bytes(
                        fname, exp_str=exp_s, sig_str=sig_s, email=mc_email, bearer_token=req_token
                    )
                    cache_ctl = "private, max-age=1800" if status == 200 else "no-store, no-cache, must-revalidate, max-age=0"
                    self._send_binary_bytes(status, ctype, raw_bytes, cache_control=cache_ctl)
                    return

            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not Found")

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path_only = parsed.path
            if path_only == "/api/admin/ai_whitelist":
                ok_adm, st_code, err_bytes = self._require_admin()
                if not ok_adm:
                    self._send_json_bytes(st_code, err_bytes)
                    return
                try:
                    content_len = int(self.headers.get("Content-Length") or 0)
                except Exception:
                    content_len = 0
                if content_len <= 0 or content_len > 32768:
                    self._send_json_bytes(
                        413 if content_len > 32768 else 400,
                        b'{"error":"invalid_body_length"}',
                    )
                    return
                try:
                    req_doc = json.loads(self.rfile.read(content_len).decode("utf-8"))
                    if not isinstance(req_doc, dict):
                        raise ValueError("not dict")
                except Exception:
                    self._send_json_bytes(400, b'{"error":"invalid_json"}')
                    return
                action = str(req_doc.get("action") or "").strip().lower()
                if action == "add":
                    emails_in = req_doc.get("emails")
                    if not isinstance(emails_in, list):
                        self._send_json_bytes(400, b'{"error":"invalid_emails"}')
                        return
                    note = str(req_doc.get("note") or "AI画图白名单")
                    snap = ai_copilot.add_unlimited_emails([str(x) for x in emails_in], note=note)
                    self._send_json_bytes(200, json.dumps({"ok": True, **snap}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    return
                if action == "toggle":
                    em = str(req_doc.get("email") or "").strip().lower()
                    is_act = bool(req_doc.get("is_active", True))
                    ok_chg, snap = ai_copilot.set_unlimited_email_active(em, is_act)
                    if not ok_chg:
                        self._send_json_bytes(400, json.dumps({"error": "cannot_modify", **snap}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                        return
                    self._send_json_bytes(200, json.dumps({"ok": True, **snap}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    return
                if action == "delete":
                    em = str(req_doc.get("email") or "").strip().lower()
                    ok_del, snap = ai_copilot.delete_unlimited_email(em)
                    if not ok_del:
                        self._send_json_bytes(400, json.dumps({"error": "cannot_delete", **snap}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                        return
                    self._send_json_bytes(200, json.dumps({"ok": True, **snap}, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    return
                self._send_json_bytes(400, b'{"error":"unsupported_action"}')
                return

            if path_only != "/api/ai_chart_plan":
                self.send_response(405)
                self.end_headers()
                return

            is_local = self._is_local_internal_request()
            user_id = "local_admin"
            user_email = ""
            if not is_local:
                auth_header = str(self.headers.get("Authorization") or "").strip()
                is_authenticated = False
                claims: Optional[Dict[str, Any]] = None
                if auth_header.lower().startswith("bearer "):
                    token = auth_header[7:].strip()
                    is_authenticated, claims = verifier.verify(token)
                if not is_authenticated or not claims:
                    self._send_json_bytes(
                        401,
                        json.dumps(
                            {
                                "error": "login_required",
                                "message": "请先免费登录（Google 3 秒一键登录）后使用 DeepSeek AI 自动画图",
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8"),
                    )
                    return
                user_id = str(claims.get("sub") or claims.get("email") or "auth_user").strip()
                user_meta = claims.get("user_metadata") if isinstance(claims.get("user_metadata"), dict) else {}
                user_email = str(claims.get("email") or user_meta.get("email") or "").strip().lower()

                client_ip = self._client_ip()
                allowed, _rem, retry_after = rate_limiter.allow(
                    f"ai:{user_id}:{client_ip}",
                    limit=min(30, eff_auth_rpm),
                )
                if not allowed:
                    self._send_json_bytes(
                        429,
                        json.dumps(
                            {
                                "error": "rate_limited",
                                "message": "AI 请求过于频繁，请稍后再试",
                                "retry_after": retry_after,
                            },
                            ensure_ascii=False,
                            separators=(",", ":"),
                        ).encode("utf-8"),
                        extra_headers={"Retry-After": str(retry_after)},
                    )
                    return

            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except Exception:
                content_len = 0
            if content_len <= 0 or content_len > 8192:
                status_code = 413 if content_len > 8192 else 400
                self._send_json_bytes(
                    status_code,
                    json.dumps(
                        {"error": "invalid_body_length", "message": "请求体大小超出限制或为空"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
                return

            try:
                raw_body = self.rfile.read(content_len)
                req_doc = json.loads(raw_body.decode("utf-8"))
                if not isinstance(req_doc, dict):
                    raise ValueError("not dict")
            except Exception:
                self._send_json_bytes(
                    400,
                    json.dumps(
                        {"error": "invalid_json", "message": "请求 JSON 格式错误"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
                return

            sym = validate_symbol(str(req_doc.get("symbol") or ""))
            tf = str(req_doc.get("tf") or "1d").strip().lower()
            mode = str(req_doc.get("mode") or "trade_plan").strip().lower()
            prompt = str(req_doc.get("prompt") or "").strip()
            ext_raw = req_doc.get("extended_hours") if "extended_hours" in req_doc else req_doc.get("ext")
            extended = (
                bool(ext_raw)
                if isinstance(ext_raw, bool)
                else str(ext_raw or "").strip().lower() in ("1", "true", "yes", "on")
            )
            byok_raw = req_doc.get("byok")
            byok = byok_raw if isinstance(byok_raw, dict) else None
            if not sym:
                self._send_json_bytes(
                    400,
                    json.dumps(
                        {"error": "invalid_symbol", "message": "请提供合法的股票或加密货币代码"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
                return

            if extended:
                try:
                    chart_status, chart_bytes = engine.get_chart_bytes(sym, tf, extended=True)
                except TypeError:
                    chart_status, chart_bytes = engine.get_chart_bytes(sym, tf)
            else:
                chart_status, chart_bytes = engine.get_chart_bytes(sym, tf)
            if chart_status != 200:
                self._send_json_bytes(chart_status, chart_bytes)
                return

            try:
                chart_payload = json.loads(chart_bytes.decode("utf-8"))
            except Exception:
                self._send_json_bytes(
                    500,
                    json.dumps(
                        {"error": "chart_decode_failed", "message": "行情结构解析失败"},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                )
                return

            if isinstance(chart_payload, dict):
                raw_zs = req_doc.get("zeno_score")
                raw_st = req_doc.get("stage")
                meta_obj = chart_payload.get("meta")
                if not isinstance(meta_obj, dict):
                    meta_obj = {}
                    chart_payload["meta"] = meta_obj
                if isinstance(raw_zs, (int, float)) and not isinstance(raw_zs, bool):
                    zs_int = int(round(float(raw_zs)))
                    if 0 <= zs_int <= 100:
                        meta_obj["zeno_score"] = zs_int
                if isinstance(raw_st, (int, float)) and not isinstance(raw_st, bool):
                    st_int = int(round(float(raw_st)))
                    if 1 <= st_int <= 4:
                        meta_obj["stage"] = st_int

            options_wall = None
            try:
                opt_status, opt_bytes = engine.get_options_wall_bytes(sym)
                if opt_status == 200:
                    options_wall = json.loads(opt_bytes.decode("utf-8"))
            except Exception:
                pass

            ai_prediction = None
            try:
                ai_status, ai_bytes = ai_reader.get_bytes(sym)
                if ai_status == 200:
                    ai_prediction = json.loads(ai_bytes.decode("utf-8"))
            except Exception:
                pass

            macro_pulse = None
            try:
                m_status, m_bytes = macro_reader.get_bytes()
                if m_status == 200:
                    macro_pulse = json.loads(m_bytes.decode("utf-8"))
            except Exception:
                pass

            out_status, out_doc = ai_copilot.analyze(
                symbol=sym,
                tf=tf,
                mode=mode,
                user_prompt=prompt,
                user_id=user_id,
                user_email=user_email,
                chart_payload=chart_payload,
                options_wall=options_wall,
                ai_prediction=ai_prediction,
                macro_pulse=macro_pulse,
                byok=byok,
            )
            self._send_json_bytes(
                out_status,
                json.dumps(out_doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            )

        def do_PUT(self) -> None:
            self.send_response(405)
            self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(405)
            self.end_headers()

    class _Server(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _Server((norm_host, int(port)), _ZenoReadOnlyHandler)


def main() -> int:
    parser = argparse.ArgumentParser(description="ZenoView standalone read-only HTTP server.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE_DIR)
    args = parser.parse_args()

    srv = create_zenoview_readonly_server(
        host=args.host,
        port=args.port,
        cache_dir=args.cache_dir,
        enable_options_scanner=True,
    )
    print(f"[ZenoView ReadOnly] Listening strictly on http://{args.host}:{args.port} (cache={args.cache_dir})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
