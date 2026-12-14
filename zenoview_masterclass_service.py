# -*- coding: utf-8 -*-
"""
ZenoView v3.8.0 — 私有大师课受控只读服务 (zenoview_masterclass_service.py)

安全与隔离红线：
1. 与 AI 画图白名单（DEFAULT_AI_UNLIMITED_EMAILS / ZENOVIEW_AI_UNLIMITED_EMAILS）100% 物理分离；
2. 默认零开放（Empty-by-default）：仅通过 Supabase RPC `check_masterclass_access()` 或独立环境变量
   `ZENOVIEW_MASTERCLASS_WHITELIST_EMAILS` 鉴权通过的登录邮箱方可访问；
3. 未登录或非白名单请求统一返回 404（不暴露课程存在与目录结构）；
4. 课程图片走短时效 HMAC-SHA256 签名 URL（防止脱离会话直接枚举资源）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

DEFAULT_MASTERCLASS_ENV_VAR = "ZENOVIEW_MASTERCLASS_WHITELIST_EMAILS"
SLUG_RE = re.compile(r"^[a-z0-9_-]{1,96}$")
ASSET_RE = re.compile(r"^[a-zA-Z0-9._-]{1,120}\.(webp|png|jpg|jpeg)$", re.IGNORECASE)

ASSET_CONTENT_TYPES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

_NOT_FOUND_JSON = b'{"error":"not_found"}'


def _load_env_fallback(base_dir: str, key: str) -> str:
    env_val = str(os.environ.get(key) or "").strip()
    if env_val:
        return env_val
    for rel in (".env", os.path.join("web-terminal", ".env.local")):
        path = os.path.join(base_dir, rel)
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    if k.strip() == key:
                        return v.strip().strip('"').strip("'")
        except Exception:
            continue
    return ""


class MasterclassAccessGuard:
    """Checks whether an authenticated user's email is in the independent Masterclass whitelist."""

    def __init__(
        self,
        supabase_url: str = "",
        supabase_anon_key: str = "",
        env_whitelist_var: str = DEFAULT_MASTERCLASS_ENV_VAR,
        whitelist_emails: Optional[Iterable[str]] = None,
        cache_ttl_sec: float = 300.0,
        rpc_caller: Optional[Callable[[str, str], bool]] = None,
    ) -> None:
        self.supabase_url = str(supabase_url or "").strip().rstrip("/")
        self.supabase_anon_key = str(supabase_anon_key or "").strip()
        self.cache_ttl_sec = max(5.0, float(cache_ttl_sec))
        self._rpc_caller = rpc_caller

        env_raw = str(os.environ.get(env_whitelist_var) or "").split(",")
        env_set = {e.strip().lower() for e in env_raw if e.strip()}
        extra_set = {str(e).strip().lower() for e in (whitelist_emails or []) if str(e).strip()}
        self._static_emails = frozenset(env_set | extra_set)

        self._lock = threading.Lock()
        self._cache: "OrderedDict[str, Tuple[bool, float]]" = OrderedDict()
        self._max_cache_entries = 256

    def _call_supabase_rpc(self, bearer_token: str) -> bool:
        if not self.supabase_url or not self.supabase_anon_key or not bearer_token:
            return False
        url = f"{self.supabase_url}/rest/v1/rpc/check_masterclass_access"
        req = urllib.request.Request(
            url,
            data=b"{}",
            headers={
                "apikey": self.supabase_anon_key,
                "Authorization": f"Bearer {bearer_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                if resp.status != 200:
                    return False
                raw = resp.read().decode("utf-8", errors="ignore").strip()
                return json.loads(raw) is True
        except Exception:
            return False

    def is_allowed(self, email: str, bearer_token: str) -> bool:
        norm_email = str(email or "").strip().lower()
        tok = str(bearer_token or "").strip()
        if not norm_email or not tok:
            return False
        if norm_email in self._static_emails:
            return True

        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(norm_email)
            if cached is not None:
                allowed, exp_ts = cached
                if now < exp_ts:
                    self._cache.move_to_end(norm_email)
                    return allowed
                del self._cache[norm_email]

        caller = self._rpc_caller or (lambda _email, t: self._call_supabase_rpc(t))
        try:
            allowed = bool(caller(norm_email, tok))
        except Exception:
            allowed = False

        with self._lock:
            self._cache[norm_email] = (allowed, now + self.cache_ttl_sec)
            self._cache.move_to_end(norm_email)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)
        return allowed


class MasterclassService:
    """Serves private Masterclass JSON & WebP assets strictly behind MasterclassAccessGuard."""

    def __init__(
        self,
        data_dir: str,
        access_guard: MasterclassAccessGuard,
        signing_secret: Optional[bytes] = None,
        asset_ttl_sec: int = 1800,
    ) -> None:
        self.data_dir = os.path.realpath(data_dir)
        self.lessons_dir = os.path.realpath(os.path.join(self.data_dir, "lessons"))
        self.assets_dir = os.path.realpath(os.path.join(self.data_dir, "assets"))
        self.access_guard = access_guard
        self._signing_secret = signing_secret or os.urandom(32)
        self.asset_ttl_sec = max(60, int(asset_ttl_sec))

    def _sign_asset(self, filename: str, exp_unix: int) -> str:
        msg = f"{filename}:{exp_unix}".encode("utf-8")
        return hmac.new(self._signing_secret, msg, hashlib.sha256).hexdigest()[:32]

    def _verify_asset_sig(self, filename: str, exp_str: str, sig_str: str) -> bool:
        if not exp_str or not sig_str:
            return False
        try:
            exp_unix = int(exp_str)
        except Exception:
            return False
        if exp_unix < int(time.time()):
            return False
        expected = self._sign_asset(filename, exp_unix)
        return hmac.compare_digest(expected, str(sig_str).strip())

    def get_index_bytes(self, email: str, bearer_token: str) -> Tuple[int, bytes]:
        if not self.access_guard.is_allowed(email, bearer_token):
            return 404, _NOT_FOUND_JSON
        idx_path = os.path.join(self.data_dir, "index.json")
        if not os.path.exists(idx_path):
            return 404, _NOT_FOUND_JSON
        try:
            with open(idx_path, "rb") as f:
                return 200, f.read()
        except Exception:
            return 404, _NOT_FOUND_JSON

    def get_lesson_bytes(self, slug: str, email: str, bearer_token: str) -> Tuple[int, bytes]:
        if not self.access_guard.is_allowed(email, bearer_token):
            return 404, _NOT_FOUND_JSON
        clean_slug = str(slug or "").strip().lower()
        if not SLUG_RE.match(clean_slug):
            return 404, _NOT_FOUND_JSON
        lesson_path = os.path.realpath(os.path.join(self.lessons_dir, f"{clean_slug}.json"))
        if not lesson_path.startswith(self.lessons_dir + os.sep) or not os.path.exists(lesson_path):
            return 404, _NOT_FOUND_JSON
        try:
            with open(lesson_path, "r", encoding="utf-8") as f:
                doc = json.load(f)
        except Exception:
            return 404, _NOT_FOUND_JSON

        exp_unix = int(time.time()) + self.asset_ttl_sec
        for blk in doc.get("blocks") or []:
            if isinstance(blk, dict) and blk.get("type") == "figure":
                raw_src = str(blk.get("src") or "").strip()
                fname = raw_src.split("?")[0].rsplit("/", 1)[-1]
                if ASSET_RE.match(fname):
                    sig = self._sign_asset(fname, exp_unix)
                    blk["src"] = f"/api/masterclass/asset/{urllib.parse.quote(fname)}?exp={exp_unix}&sig={sig}"

        return 200, json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    def get_asset_bytes(
        self,
        filename: str,
        exp_str: str = "",
        sig_str: str = "",
        email: str = "",
        bearer_token: str = "",
    ) -> Tuple[int, str, bytes]:
        clean_name = str(filename or "").strip()
        if ".." in clean_name or "/" in clean_name or "\\" in clean_name or not ASSET_RE.match(clean_name):
            return 404, "application/json; charset=utf-8", _NOT_FOUND_JSON

        authorized = self._verify_asset_sig(clean_name, exp_str, sig_str) or self.access_guard.is_allowed(email, bearer_token)
        if not authorized:
            return 404, "application/json; charset=utf-8", _NOT_FOUND_JSON

        asset_path = os.path.realpath(os.path.join(self.assets_dir, clean_name))
        if not asset_path.startswith(self.assets_dir + os.sep) or not os.path.exists(asset_path):
            return 404, "application/json; charset=utf-8", _NOT_FOUND_JSON

        ext = os.path.splitext(clean_name)[1].lower()
        ctype = ASSET_CONTENT_TYPES.get(ext, "application/octet-stream")
        try:
            with open(asset_path, "rb") as f:
                return 200, ctype, f.read()
        except Exception:
            return 404, "application/json; charset=utf-8", _NOT_FOUND_JSON


def build_default_masterclass_service(base_dir: str, supabase_url: str = "") -> MasterclassService:
    eff_url = str(supabase_url or "").strip().rstrip("/") or _load_env_fallback(base_dir, "SUPABASE_URL") or _load_env_fallback(base_dir, "VITE_SUPABASE_URL")
    eff_anon = (
        _load_env_fallback(base_dir, "SUPABASE_ANON_KEY")
        or _load_env_fallback(base_dir, "VITE_SUPABASE_ANON_KEY")
    )
    guard = MasterclassAccessGuard(
        supabase_url=eff_url,
        supabase_anon_key=eff_anon,
    )
    return MasterclassService(
        data_dir=os.path.join(base_dir, "private_masterclass"),
        access_guard=guard,
    )
