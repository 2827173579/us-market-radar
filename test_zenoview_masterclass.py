# -*- coding: utf-8 -*-
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from zenoview_masterclass_service import MasterclassAccessGuard, MasterclassService
from zenoview_readonly_server import create_zenoview_readonly_server


class _DummyOnDemand:
    def get_chart_bytes(self, sym, tf):
        return 200, b"{}"

    def get_options_wall_bytes(self, sym):
        return 200, b"{}"

    def get_quote_bytes(self, sym):
        return 200, b"{}"

    def get_live_quotes_v2_bytes(self):
        return 200, b"{}"

    def get_cn_quotes_bytes(self, syms):
        return 200, b"{}"


class _DummyJwtVerifier:
    def __init__(self, tokens: Dict[str, Dict[str, Any]]) -> None:
        self._tokens = tokens

    def verify(self, token: str) -> Tuple[bool, Optional[Dict[str, Any]]]:
        claims = self._tokens.get(token)
        if not claims:
            return False, None
        return True, claims


def _make_sample_masterclass_dir(root: Path) -> Path:
    mc = root / "private_masterclass"
    (mc / "lessons").mkdir(parents=True, exist_ok=True)
    (mc / "assets").mkdir(parents=True, exist_ok=True)

    (mc / "index.json").write_text(
        json.dumps(
            {
                "brand": "ZenoView",
                "title": "ZenoView 交易大师课",
                "chapters": [{"slug": "start", "title": "开始之前", "group": "打地基", "count": 1, "lessons": []}],
                "lessons_flat": [{"slug": "expectancy", "title": "期望值"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (mc / "lessons" / "expectancy.json").write_text(
        json.dumps(
            {
                "slug": "expectancy",
                "title": "期望值",
                "blocks": [
                    {"type": "p", "text": "正期望值是交易系统盈利的前提。"},
                    {"type": "figure", "src": "/api/masterclass/asset/fig_demo.webp", "caption": "图 1 示例"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (mc / "assets" / "fig_demo.webp").write_bytes(b"RIFFDEMO_WEBP_BYTES")
    return mc


def _http_get(url: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, headers=headers or {}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_masterclass_whitelist_is_separate_from_ai_whitelist(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ZENOVIEW_MASTERCLASS_WHITELIST_EMAILS", raising=False)
    mc_dir = _make_sample_masterclass_dir(tmp_path)

    # AI copilot VIP email must NOT automatically get Masterclass access when RPC returns False
    guard = MasterclassAccessGuard(rpc_caller=lambda email, tok: email == "vip-course@example.com")
    svc = MasterclassService(data_dir=str(mc_dir), access_guard=guard, signing_secret=b"test-secret-key-32-bytes-1234567")

    st_ai, _ = svc.get_index_bytes("a18669358277@gmail.com", "tok-ai-user")
    assert st_ai == 404

    st_guest, _ = svc.get_index_bytes("", "")
    assert st_guest == 404

    st_vip, body_vip = svc.get_index_bytes("VIP-COURSE@example.com", "tok-vip")
    assert st_vip == 200
    assert "ZenoView 交易大师课" in body_vip.decode("utf-8")


def test_http_masterclass_routes_auth_signed_assets_and_traversal_block(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ZENOVIEW_MASTERCLASS_WHITELIST_EMAILS", raising=False)
    mc_dir = _make_sample_masterclass_dir(tmp_path)

    guard = MasterclassAccessGuard(
        rpc_caller=lambda email, tok: email == "course-vip@example.com" and tok == "tok-course",
        cache_ttl_sec=60.0,
    )
    svc = MasterclassService(
        data_dir=str(mc_dir),
        access_guard=guard,
        signing_secret=b"unit-test-hmac-secret-32-bytes!!",
        asset_ttl_sec=300,
    )
    verifier = _DummyJwtVerifier(
        {
            "tok-ai-only": {"sub": "u1", "email": "a18669358277@gmail.com"},
            "tok-nonvip": {"sub": "u2", "email": "normal@example.com"},
            "tok-course": {"sub": "u3", "email": "course-vip@example.com"},
        }
    )

    srv = create_zenoview_readonly_server(
        host="127.0.0.1",
        port=0,
        cache_dir=str(tmp_path),
        ondemand_engine=_DummyOnDemand(),
        jwt_verifier=verifier,
        masterclass_service=svc,
    )
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        # 1. Guest / non-VIP / AI-only user -> strict 404
        for hdrs in (
            {"CF-Connecting-IP": "1.2.3.4"},
            {"CF-Connecting-IP": "1.2.3.4", "Authorization": "Bearer tok-nonvip"},
            {"CF-Connecting-IP": "1.2.3.4", "Authorization": "Bearer tok-ai-only"},
        ):
            st, _ = _http_get(f"{base}/api/masterclass/index", hdrs)
            assert st == 404
            st_l, _ = _http_get(f"{base}/api/masterclass/lesson?slug=expectancy", hdrs)
            assert st_l == 404
            st_a, _ = _http_get(f"{base}/api/masterclass/asset/fig_demo.webp", hdrs)
            assert st_a == 404

        # 2. Course VIP -> 200 index & 200 lesson with signed asset URL
        vip_hdr = {"CF-Connecting-IP": "1.2.3.4", "Authorization": "Bearer tok-course"}
        st_idx, b_idx = _http_get(f"{base}/api/masterclass/index", vip_hdr)
        assert st_idx == 200
        assert json.loads(b_idx.decode("utf-8"))["brand"] == "ZenoView"

        st_les, b_les = _http_get(f"{base}/api/masterclass/lesson?slug=expectancy", vip_hdr)
        assert st_les == 200
        les_doc = json.loads(b_les.decode("utf-8"))
        signed_src = les_doc["blocks"][1]["src"]
        assert "exp=" in signed_src and "sig=" in signed_src

        # 3. Signed asset succeeds even cleanly as browser <img> fetch without auth header
        st_img, b_img = _http_get(f"{base}{signed_src}", {"CF-Connecting-IP": "1.2.3.4"})
        assert st_img == 200
        assert b_img == b"RIFFDEMO_WEBP_BYTES"

        # 4. Tampered signature or expired timestamp or traversal -> 404
        tampered = signed_src[:-4] + "0000"
        st_bad, _ = _http_get(f"{base}{tampered}", {"CF-Connecting-IP": "1.2.3.4"})
        assert st_bad == 404

        expired = f"/api/masterclass/asset/fig_demo.webp?exp={int(time.time()) - 10}&sig=deadbeef"
        st_exp, _ = _http_get(f"{base}{expired}", {"CF-Connecting-IP": "1.2.3.4"})
        assert st_exp == 404

        st_trav, _ = _http_get(f"{base}/api/masterclass/asset/..%2Findex.json", vip_hdr)
        assert st_trav == 404
    finally:
        srv.shutdown()
        srv.server_close()
