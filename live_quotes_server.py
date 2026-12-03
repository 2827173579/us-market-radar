# -*- coding: utf-8 -*-
"""
方案 B1：10 秒级只读实时报价服务 (live_quotes_server.py)

安全与隔离红线：
1. HTTP 服务严格绑定 127.0.0.1（严禁绑定 0.0.0.0 暴露公网端口），仅由本机 cloudflared 隧道转发；
2. HTTP 请求处理函数严格只读内存/本地原子 JSON 文件，绝不在请求路径中触发任何上游抓取；
3. CORS 仅放行指定 GitHub Pages 域名 (https://2827173579.github.io)；
4. 纯只读展示提速层：绝不触碰三份生产账本或 V5.4 / V5.5.1 策略参数。
"""

import json
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterable, Optional, Set, Tuple

try:
    import zoneinfo
    ET_TZ = zoneinfo.ZoneInfo("America/New_York")
    KST_TZ = zoneinfo.ZoneInfo("Asia/Seoul")
except Exception:
    ET_TZ = timezone(timedelta(hours=-5))
    KST_TZ = timezone(timedelta(hours=9))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LIVE_QUOTES_HOST = "127.0.0.1"
DEFAULT_LIVE_QUOTES_PORT = 8788
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ALLOWED_CORS_ORIGINS = frozenset({"https://2827173579.github.io"})

DEFAULT_LIVE_QUOTES_PATH = os.path.join(BASE_DIR, "data_cache", "live_quotes.json")
DEFAULT_TUNNEL_URL_PATH = os.path.join(BASE_DIR, "data_cache", "live_quotes_tunnel_url.txt")
DEFAULT_SNAPSHOT_PATH = os.path.join(BASE_DIR, "data_cache", "latest_radar_snapshot.json")
DEFAULT_SR_ANCHORS_PATH = os.path.join(BASE_DIR, "data_cache", "daily_sr_anchors.json")
DEFAULT_FORECAST_PATH = os.path.join(BASE_DIR, "data_cache", "intraday_path_forecasts.json")

KRX_TICKERS = frozenset({"KOSPI", "SKHYNIX", "SAMSUNG"})
BINANCE_PERP_TICKERS = frozenset({"SKHYNIX", "SAMSUNG"})
CRYPTO_COMMODITY_TICKERS = frozenset({"BTC-USD", "XAUUSD"})

_TUNNEL_URL_RE = re.compile(r"^https://[a-zA-Z0-9][a-zA-Z0-9.-]{2,120}(?::\d{2,5})?$")

_MEM_LOCK = threading.Lock()
_LATEST_JSON_BYTES: bytes = b""
_LATEST_META: Dict[str, Any] = {"ts": 0, "count": 0, "size_bytes": 0}

_DAEMON_LOCK = threading.Lock()
_DAEMON_STARTED = False
_HTTP_SERVER_REF: Optional[ThreadingHTTPServer] = None


def _safe_float(val: Any) -> Optional[float]:
    try:
        if val is None or val == "" or isinstance(val, bool):
            return None
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return f
    except Exception:
        return None


def _load_json_safe(path: str) -> Dict[str, Any]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def read_active_tunnel_url(
    url_path: str = DEFAULT_TUNNEL_URL_PATH,
    env_override: Optional[str] = None,
) -> str:
    """
    读取当前活跃的 cloudflared HTTPS 隧道地址（支持环境变量或文件注入），
    严格校验为合法 https://host 格式，异常或缺失时返回空字符串（前端自动静默兜底）。
    """
    raw = env_override if env_override is not None else os.environ.get("LIVE_QUOTES_TUNNEL_URL", "")
    raw = str(raw or "").strip().rstrip("/")
    if not raw and url_path and os.path.exists(url_path):
        try:
            with open(url_path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    cand = line.strip().rstrip("/")
                    if cand.startswith("https://"):
                        raw = cand
                        break
        except Exception:
            raw = ""
    if not raw or not _TUNNEL_URL_RE.match(raw):
        return ""
    return raw


def _compute_active_wallclock_slot(
    ticker: str,
    session_code: str,
    cur_et: datetime,
    cur_kst: datetime,
) -> Optional[int]:
    """计算当前处于盘中交易时段标的的 5 分钟时间槽下标（用于前端实时推进橙线最新点）。"""
    tk = str(ticker or "").upper()
    if tk in KRX_TICKERS:
        if cur_kst.weekday() >= 5:
            return None
        hm = cur_kst.hour * 60 + cur_kst.minute
        if 9 * 60 <= hm <= 15 * 60 + 30:
            return max(0, min(78, (hm - 9 * 60) // 5))
        return None
    if tk in CRYPTO_COMMODITY_TICKERS:
        return None
    if str(session_code or "").upper() == "REGULAR" and cur_et.weekday() < 5:
        hm = cur_et.hour * 60 + cur_et.minute
        if 9 * 60 + 30 <= hm <= 16 * 60:
            return max(0, min(78, (hm - (9 * 60 + 30)) // 5))
    return None


def build_live_quotes_payload(
    snapshot_doc: Optional[Dict[str, Any]] = None,
    sr_anchors: Optional[Dict[str, Any]] = None,
    fast_quotes: Optional[Dict[str, Dict[str, Any]]] = None,
    session_code: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    构造极轻只读 live_quotes.json 载荷（全池 ~84 只标的，约 6~9 KB）：
    仅包含现价、涨跌幅、盘外价、当前 5m 橙线槽位、距 S1/R1 百分比及非 IDLE 触碰诊断。
    """
    dt_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    cur_et = dt_utc.astimezone(ET_TZ)
    cur_kst = dt_utc.astimezone(KST_TZ)

    snap = snapshot_doc if isinstance(snapshot_doc, dict) else {}
    base_tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    eff_session = str(session_code or snap.get("session_code") or "").upper() or "OVERNIGHT"
    sr_map = sr_anchors if isinstance(sr_anchors, dict) else {}
    if isinstance(sr_map.get("tickers"), dict):
        sr_map = sr_map["tickers"]
    fq_map = fast_quotes if isinstance(fast_quotes, dict) else {}

    all_keys = list(dict.fromkeys(
        [str(k).upper() for k in base_tickers.keys()] + [str(k).upper() for k in fq_map.keys()]
    ))

    q_out: Dict[str, Dict[str, Any]] = {}
    is_ext_session = eff_session in ("PRE_MARKET", "POST_MARKET", "OVERNIGHT")

    for tk in all_keys:
        base = base_tickers.get(tk) if isinstance(base_tickers.get(tk), dict) else {}
        fq = fq_map.get(tk) if isinstance(fq_map.get(tk), dict) else {}

        base_last = _safe_float(base.get("last")) or _safe_float(base.get("price"))
        base_active = _safe_float(base.get("active_price")) or base_last
        prev_close = _safe_float(base.get("prev_close"))
        base_pct = _safe_float(base.get("pct_change"))
        if prev_close is None and base_last and base_last > 0 and base_pct is not None and (100.0 + base_pct) > 1e-6:
            prev_close = base_last / (1.0 + base_pct / 100.0)

        fq_px = _safe_float(fq.get("active_price")) or _safe_float(fq.get("price")) or _safe_float(fq.get("last"))
        fq_pct = _safe_float(fq.get("pct_change"))

        is_24h_or_krx = (tk in KRX_TICKERS) or (tk in CRYPTO_COMMODITY_TICKERS)
        if is_ext_session and not is_24h_or_krx:
            # 延展时段：保留正股收盘价作为 p/c，实时盘外价写入 ep/ec
            reg_px = base_last or fq_px
            ext_px = fq_px or _safe_float(base.get("ext_price"))
            if not reg_px and not ext_px:
                continue
            main_px = reg_px or ext_px
            main_pct = base_pct if base_pct is not None else 0.0
            active_px = ext_px or main_px
            ext_pct = None
            if ext_px and main_px and main_px > 0:
                ext_pct = round(((ext_px - main_px) / main_px) * 100.0, 2)
        else:
            # 常规盘 / 韩盘 / 24H 资产：最新价即主价 p
            main_px = fq_px or base_active or base_last
            if not main_px or main_px <= 0:
                continue
            active_px = main_px
            if fq_pct is not None:
                main_pct = fq_pct
            elif prev_close and prev_close > 0:
                main_pct = ((main_px - prev_close) / prev_close) * 100.0
            elif base_pct is not None:
                main_pct = base_pct
            else:
                main_pct = 0.0
            ext_px = None
            ext_pct = None

        row: Dict[str, Any] = {
            "p": round(float(main_px), 4 if float(main_px) < 10.0 else 2),
            "c": round(float(main_pct), 2),
        }
        if ext_px and ext_px > 0:
            row["ep"] = round(float(ext_px), 4 if float(ext_px) < 10.0 else 2)
            if ext_pct is not None:
                row["ec"] = round(float(ext_pct), 2)

        slot = _compute_active_wallclock_slot(tk, eff_session, cur_et, cur_kst)
        if slot is not None:
            row["slot"] = int(slot)

        # S1 / R1 实时百分比距离
        anc = sr_map.get(tk) if isinstance(sr_map.get(tk), dict) else {}
        s1 = _safe_float(anc.get("anchor_s1")) or _safe_float(base.get("s1"))
        r1 = _safe_float(anc.get("anchor_r1")) or _safe_float(base.get("r1"))
        if active_px and active_px > 0:
            if s1 and s1 > 0:
                row["s1d"] = round(((active_px - s1) / s1) * 100.0, 2)
            if r1 and r1 > 0:
                row["r1d"] = round(((active_px - r1) / r1) * 100.0, 2)

        # 非 IDLE 触碰诊断（零冗余：IDLE 时省略字段保持总包 ~8 KB）
        td = base.get("sr_touch_diag") if isinstance(base.get("sr_touch_diag"), dict) else None
        if td:
            t_state = str(td.get("touch_state") or "IDLE").upper()
            if t_state and t_state != "IDLE":
                row["ts"] = t_state
                if td.get("touch_label"):
                    row["tl"] = str(td["touch_label"])
                if td.get("touch_tone"):
                    row["tt"] = str(td["touch_tone"])

        q_out[tk] = row

    return {
        "v": 1,
        "ts": int(dt_utc.timestamp()),
        "updated_et": cur_et.strftime("%Y-%m-%d %H:%M:%S"),
        "updated_utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "session": eff_session,
        "count": len(q_out),
        "q": q_out,
    }


def write_live_quotes_snapshot(
    payload: Dict[str, Any],
    json_path: str = DEFAULT_LIVE_QUOTES_PATH,
) -> Tuple[bytes, int]:
    """原子落盘并刷新内存只读缓冲，返回 (json_bytes, size_bytes)。"""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if json_path:
        os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
        tmp = f"{json_path}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, json_path)
    with _MEM_LOCK:
        global _LATEST_JSON_BYTES
        _LATEST_JSON_BYTES = raw
        _LATEST_META["ts"] = int(payload.get("ts") or time.time())
        _LATEST_META["count"] = int(payload.get("count") or 0)
        _LATEST_META["size_bytes"] = len(raw)
    return raw, len(raw)


def get_cached_live_quotes_bytes(json_path: str = DEFAULT_LIVE_QUOTES_PATH) -> bytes:
    """只读获取最新 JSON 字节（纯内存优先，内存空时仅读本地原子文件，绝不发起外部网络请求）。"""
    global _LATEST_JSON_BYTES
    with _MEM_LOCK:
        if _LATEST_JSON_BYTES:
            return _LATEST_JSON_BYTES
    if json_path and os.path.exists(json_path):
        try:
            with open(json_path, "rb") as f:
                raw = f.read()
            if raw:
                with _MEM_LOCK:
                    _LATEST_JSON_BYTES = raw
                    _LATEST_META["size_bytes"] = len(raw)
                return raw
        except Exception:
            pass
    return b'{"v":1,"ts":0,"session":"UNKNOWN","count":0,"q":{}}'


def sync_baseline_from_radar_cycle(
    snapshot_doc: Optional[Dict[str, Any]] = None,
    sr_anchors: Optional[Dict[str, Any]] = None,
    session_code: Optional[str] = None,
    json_path: str = DEFAULT_LIVE_QUOTES_PATH,
) -> Tuple[Dict[str, Any], int]:
    """主雷达每轮结束后立即同步最新基线到 live_quotes.json（零额外网络请求）。"""
    payload = build_live_quotes_payload(
        snapshot_doc=snapshot_doc,
        sr_anchors=sr_anchors,
        fast_quotes=None,
        session_code=session_code,
    )
    _, sz = write_live_quotes_snapshot(payload, json_path=json_path)
    return payload, sz


def _fetch_all_fast_quotes_for_live_feed(
    tickers: Iterable[str],
    session_code: str,
    cur_kst: datetime,
    timeout: float = 3.0,
) -> Dict[str, Dict[str, Any]]:
    """
    轻量 10 秒快刷抓取（严控并发与频控）：
    - 周末休市：仅抓 24H 资产 (BTC-USD / XAUUSD / SKHYNIX / SAMSUNG)，美股 0 请求；
    - 工作日：美股走 binance_equity_feed (5 线程 ~3.3s，内置 429 自动退避) + 币安永续 + 活跃时段 KOSPI/BTC/XAUUSD。
    """
    out: Dict[str, Dict[str, Any]] = {}
    tks = [str(t).strip().upper() for t in tickers if t]
    if not tks:
        return out

    is_weekend = str(session_code or "").upper() == "WEEKEND"
    krx_open = (cur_kst.weekday() < 5) and (8 * 60 + 55 <= (cur_kst.hour * 60 + cur_kst.minute) <= 15 * 60 + 35)

    us_tks = [] if is_weekend else [
        t for t in tks if t not in KRX_TICKERS and t not in CRYPTO_COMMODITY_TICKERS
    ]
    perp_tks = [t for t in tks if t in BINANCE_PERP_TICKERS]
    yf_fast_tks = [t for t in tks if t in CRYPTO_COMMODITY_TICKERS]
    if "KOSPI" in tks and krx_open:
        yf_fast_tks.append("KOSPI")

    # 1) 美股 79 只通过币安美股 L1 并发抓取（~3.3s，不打 Yahoo）
    if us_tks:
        try:
            import binance_equity_feed as _bn_ef
            bn_q, _ = _bn_ef.fetch_binance_equity_quotes(us_tks, max_workers=5, timeout=min(2.8, timeout))
            for k, v in (bn_q or {}).items():
                px = _safe_float(v.get("price"))
                if px and px > 0:
                    out[k] = {"active_price": px, "last": px, "source": "binance_eq"}
        except Exception:
            pass

    # 2) 币安永续 (SKHYNIX / SAMSUNG) + KOSPI/BTC/XAUUSD 并发快抓 (<0.5s)
    try:
        import corridor_band_sentinel as _cbs
        tasks = []
        for t in perp_tks:
            tasks.append((t, _cbs._fetch_binance_perp_fast))
        for t in yf_fast_tks:
            tasks.append((t, _cbs._fetch_yahoo_v8_fast))
        if tasks:
            with ThreadPoolExecutor(max_workers=min(5, len(tasks))) as ex:
                futs = {ex.submit(fn, t, timeout): t for t, fn in tasks}
                for fut in as_completed(futs):
                    tk = futs[fut]
                    try:
                        q = fut.result()
                        if isinstance(q, dict) and _safe_float(q.get("active_price")):
                            out[tk] = q
                    except Exception:
                        pass
    except Exception:
        pass

    return out


def refresh_live_quotes_once(
    snapshot_path: str = DEFAULT_SNAPSHOT_PATH,
    sr_anchors_path: str = DEFAULT_SR_ANCHORS_PATH,
    json_path: str = DEFAULT_LIVE_QUOTES_PATH,
    fetch_fn: Optional[Callable[..., Dict[str, Dict[str, Any]]]] = None,
    now_utc: Optional[datetime] = None,
) -> Tuple[Dict[str, Any], int, float]:
    """执行一次 10 秒快刷并原子写入 live_quotes.json，返回 (payload, size_bytes, elapsed_ms)。"""
    t0 = time.perf_counter()
    dt_utc = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    cur_kst = dt_utc.astimezone(KST_TZ)

    snap = _load_json_safe(snapshot_path)
    sr_doc = _load_json_safe(sr_anchors_path)
    session_code = str(snap.get("session_code") or "").upper()
    if not session_code:
        try:
            import integrated_market_radar as _imr
            session_code, _ = _imr.get_us_market_session()
        except Exception:
            session_code = "OVERNIGHT"

    base_tickers = snap.get("tickers") if isinstance(snap.get("tickers"), dict) else {}
    tks = list(base_tickers.keys())
    fast_fetcher = fetch_fn or _fetch_all_fast_quotes_for_live_feed
    fast_quotes = fast_fetcher(tks, session_code, cur_kst) if tks else {}

    payload = build_live_quotes_payload(
        snapshot_doc=snap,
        sr_anchors=sr_doc,
        fast_quotes=fast_quotes,
        session_code=session_code,
        now_utc=dt_utc,
    )
    _, sz = write_live_quotes_snapshot(payload, json_path=json_path)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return payload, sz, elapsed_ms


def create_live_quotes_http_server(
    host: str = DEFAULT_LIVE_QUOTES_HOST,
    port: int = DEFAULT_LIVE_QUOTES_PORT,
    json_path: str = DEFAULT_LIVE_QUOTES_PATH,
    allowed_origins: Optional[Set[str]] = None,
) -> ThreadingHTTPServer:
    """
    创建严格绑定 127.0.0.1 的只读 HTTP 服务器：
    - 严禁绑定 0.0.0.0 或非回环地址；
    - 仅服务 GET/OPTIONS /live_quotes.json 与 /healthz；
    - 绝不在 HTTP 请求中触发任何上游 API 抓取；
    - CORS 仅放行 allowed_origins 中的精确来源。
    """
    norm_host = str(host or "").strip().lower()
    if norm_host not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(
            f"Security violation: live_quotes_server must bind strictly to loopback (127.0.0.1), got '{host}'"
        )
    cors_set = frozenset(allowed_origins) if allowed_origins is not None else ALLOWED_CORS_ORIGINS

    class _ReadOnlyLiveQuotesHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_cors_headers(self) -> None:
            origin = str(self.headers.get("Origin") or "").strip()
            self.send_header("Vary", "Origin")
            if origin and origin in cors_set:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Accept")
                self.send_header("Access-Control-Max-Age", "600")

        def do_OPTIONS(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only not in ("/live_quotes.json", "/healthz"):
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(204)
            self._send_cors_headers()
            self.end_headers()

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/live_quotes.json":
                body = get_cached_live_quotes_bytes(json_path=json_path)
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path_only == "/healthz":
                with _MEM_LOCK:
                    meta = dict(_LATEST_META)
                body = json.dumps({"ok": True, **meta}, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store, max-age=0")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not Found")

        def do_POST(self) -> None:
            self.send_response(405)
            self.end_headers()

        def do_PUT(self) -> None:
            self.send_response(405)
            self.end_headers()

        def do_DELETE(self) -> None:
            self.send_response(405)
            self.end_headers()

    class _LoopbackThreadingServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _LoopbackThreadingServer((norm_host, int(port)), _ReadOnlyLiveQuotesHandler)


def start_live_quotes_daemon_threads(
    interval_sec: int = 10,
    host: str = DEFAULT_LIVE_QUOTES_HOST,
    port: int = DEFAULT_LIVE_QUOTES_PORT,
    json_path: str = DEFAULT_LIVE_QUOTES_PATH,
) -> bool:
    """
    在主雷达守护进程内幂等启动：
    1) 127.0.0.1:8788 只读 HTTP 服务线程（供 cloudflared 隧道安全转发）；
    2) 10 秒后台快刷线程（原子更新 live_quotes.json 与内存缓冲）。
    """
    global _DAEMON_STARTED, _HTTP_SERVER_REF
    with _DAEMON_LOCK:
        if _DAEMON_STARTED:
            return False
        _DAEMON_STARTED = True

    step = max(8, int(interval_sec))

    # 1. 启动严格 127.0.0.1 只读 HTTP 线程
    try:
        srv = create_live_quotes_http_server(host=host, port=port, json_path=json_path)
        _HTTP_SERVER_REF = srv
        th_http = threading.Thread(target=srv.serve_forever, name="LiveQuotesLoopbackHTTP", daemon=True)
        th_http.start()
        print(f"⚡ [LiveQuotes B1] 只读实时接口已启动: http://{host}:{port}/live_quotes.json (严格仅监听 127.0.0.1 · CORS={sorted(ALLOWED_CORS_ORIGINS)})")
    except Exception as e:
        print(f"  [!] LiveQuotes 127.0.0.1 HTTP 线程启动降级: {e}")

    # 2. 启动 10 秒后台快刷线程
    def _poll_loop() -> None:
        print(f"⚡ [LiveQuotes B1] 启动 10 秒极速跳价后台线程 (每 {step}s 原子刷新 live_quotes.json)...")
        time.sleep(3)
        while True:
            t0 = time.perf_counter()
            try:
                payload, sz, ms = refresh_live_quotes_once(json_path=json_path)
                if payload.get("count", 0) > 0:
                    # 仅在首个循环或偶发慢耗时(>8s)打印，避免刷屏 journalctl
                    if ms > 8000.0:
                        print(f"  [LiveQuotes B1] 刷新 {payload['count']} 标的 ({sz/1024:.1f} KB | {ms:.0f}ms)")
            except Exception as e:
                print(f"  [!] [LiveQuotes B1] 后台快刷异常: {e}")
            elapsed = time.perf_counter() - t0
            time.sleep(max(2.0, step - elapsed))

    th_poll = threading.Thread(target=_poll_loop, name="LiveQuotes10sPoller", daemon=True)
    th_poll.start()
    return True
