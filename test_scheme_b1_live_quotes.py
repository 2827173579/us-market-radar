import datetime
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

import create_futu_terminal as cft
import live_quotes_server as lqs


class TestSchemeB1LiveQuotes(unittest.TestCase):
    def test_01_refuses_non_loopback_bind(self):
        for bad_host in ("0.0.0.0", "84.12.188.107", "", "192.168.1.10"):
            with self.assertRaises(ValueError):
                lqs.create_live_quotes_http_server(host=bad_host, port=0)

    def test_02_loopback_readonly_http_and_strict_cors(self):
        with tempfile.TemporaryDirectory() as td:
            jpath = os.path.join(td, "live_quotes.json")
            payload = lqs.build_live_quotes_payload(
                snapshot_doc={
                    "session_code": "REGULAR",
                    "tickers": {
                        "NVDA": {
                            "last": 140.0,
                            "pct_change": 2.5,
                            "prev_close": 136.58,
                            "s1": 138.0,
                            "r1": 145.0,
                            "sr_touch_diag": {
                                "touch_state": "SWEEP_RECLAIM",
                                "touch_label": "⚡ 扫损收回",
                                "touch_tone": "bull",
                            },
                        }
                    },
                },
                fast_quotes={"NVDA": {"active_price": 141.2, "last": 141.2}},
                session_code="REGULAR",
                now_utc=datetime.datetime(2026, 12, 3, 15, 0, tzinfo=datetime.timezone.utc),
            )
            lqs.write_live_quotes_snapshot(payload, json_path=jpath)

            srv = lqs.create_live_quotes_http_server(host="127.0.0.1", port=0, json_path=jpath)
            port = srv.server_address[1]
            self.assertEqual(srv.server_address[0], "127.0.0.1")
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"

                # 1) Allowed GitHub Pages Origin -> CORS allowed
                req_ok = urllib.request.Request(
                    f"{base}/live_quotes.json",
                    headers={"Origin": "https://2827173579.github.io"},
                )
                with urllib.request.urlopen(req_ok, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "https://2827173579.github.io")
                    self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
                    doc = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(doc["count"], 1)
                    self.assertAlmostEqual(doc["q"]["NVDA"]["p"], 141.2, places=2)
                    self.assertEqual(doc["q"]["NVDA"]["ts"], "SWEEP_RECLAIM")
                    self.assertEqual(doc["q"]["NVDA"]["slot"], 6)  # 10:00 ET = slot 6

                # 2) Unauthorized Origin -> NO Access-Control-Allow-Origin header
                req_evil = urllib.request.Request(
                    f"{base}/live_quotes.json",
                    headers={"Origin": "https://evil.example.com"},
                )
                with urllib.request.urlopen(req_evil, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

                # 3) OPTIONS preflight for allowed origin -> 204
                req_opt = urllib.request.Request(
                    f"{base}/live_quotes.json",
                    method="OPTIONS",
                    headers={"Origin": "https://2827173579.github.io"},
                )
                with urllib.request.urlopen(req_opt, timeout=3) as resp:
                    self.assertEqual(resp.status, 204)
                    self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "https://2827173579.github.io")

                # 4) Unknown path -> 404; POST -> 405
                with self.assertRaises(urllib.error.HTTPError) as ctx404:
                    urllib.request.urlopen(f"{base}/secret.json", timeout=3)
                self.assertEqual(ctx404.exception.code, 404)

                req_post = urllib.request.Request(f"{base}/live_quotes.json", method="POST", data=b"{}")
                with self.assertRaises(urllib.error.HTTPError) as ctx405:
                    urllib.request.urlopen(req_post, timeout=3)
                self.assertEqual(ctx405.exception.code, 405)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_03_payload_size_compact_for_84_tickers(self):
        tickers = {}
        for i in range(84):
            tk = f"TK{i:02d}"
            tickers[tk] = {
                "last": 100.0 + i,
                "pct_change": round((i % 7) - 3.12, 2),
                "prev_close": 100.0 + i,
                "s1": 95.0 + i,
                "r1": 105.0 + i,
                "sr_touch_diag": {"touch_state": "IDLE"} if i % 10 != 0 else {
                    "touch_state": "REAL_BUYING",
                    "touch_label": "🔥 真买盘承接",
                    "touch_tone": "bull",
                },
            }
        payload = lqs.build_live_quotes_payload(
            snapshot_doc={"session_code": "REGULAR", "tickers": tickers},
            session_code="REGULAR",
            now_utc=datetime.datetime(2026, 12, 3, 15, 30, tzinfo=datetime.timezone.utc),
        )
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.assertEqual(payload["count"], 84)
        self.assertLess(len(raw), 12 * 1024, f"Expected compact <12KB payload, got {len(raw)} bytes")

    def test_04_tunnel_url_validation_and_html_injection(self):
        with tempfile.TemporaryDirectory() as td:
            upath = os.path.join(td, "tunnel.txt")
            with open(upath, "w", encoding="utf-8") as f:
                f.write("https://radar-test-123.trycloudflare.com/\n")
            self.assertEqual(lqs.read_active_tunnel_url(url_path=upath, env_override=""), "https://radar-test-123.trycloudflare.com")

            # Reject insecure http or path/XSS injection
            for bad in ("http://84.12.188.107:8788", "https://bad.com/path?a=1", "javascript:alert(1)", "https://bad host.com"):
                self.assertEqual(lqs.read_active_tunnel_url(url_path=upath, env_override=bad), "")

        html = cft.build_futu_terminal_html(
            stocks_data=[{
                "ticker": "NVDA", "name": "英伟达", "last": 140.0, "pct_change": 1.2,
                "ma50": 135.0, "bias": 3.7, "atr": 4.2, "rsi": 55.0, "vol_ratio": 1.1,
                "signal": "观望", "category": "芯片与半导体",
            }],
            macro_data={
                "SPY": {"ticker": "SPY", "name": "标普500", "last": 600.0, "pct_change": 0.4, "ma50": 590.0, "bias": 1.7, "atr": 5.0, "rsi": 52.0, "vol_ratio": 1.0, "signal": "观望"}
            },
            weather_info={"weather": "晴天", "tactics": "稳步持有"},
            update_time_str="2026-12-03 10:00:00",
            sync_side_effects=False,
            live_quotes_url="https://demo-radar.trycloudflare.com",
        )
        self.assertIn('const LIVE_QUOTES_BASE_URL = "https://demo-radar.trycloudflare.com";', html)
        self.assertIn("const LIVE_QUOTES_INTERVAL_MS = 10000;", html)
        self.assertIn('id="liveQuotesPill"', html)
        self.assertIn("LIVE 10s", html)
        self.assertIn("静态兜底", html)
        self.assertIn("document.visibilityState", html)
        self.assertIn("visibilitychange", html)
        self.assertIn("applyLiveQuotesPayload", html)


if __name__ == "__main__":
    unittest.main()
