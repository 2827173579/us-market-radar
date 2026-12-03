#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
cloudflared Quick Tunnel 守护包装器 (run_cloudflared_live_quotes.py)
- 仅转发本机 http://127.0.0.1:8788 只读实时接口；
- 实时捕获 cloudflared 分配的 https://*.trycloudflare.com 域名并原子写入
  data_cache/live_quotes_tunnel_url.txt，供主雷达每轮自动注入前端自愈；
- 正确转发 SIGTERM/SIGINT 给子进程，确保 systemd 平滑重启无孤儿进程。
"""

import os
import re
import signal
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
URL_FILE = os.path.join(BASE_DIR, "data_cache", "live_quotes_tunnel_url.txt")
TARGET_URL = os.environ.get("LIVE_QUOTES_LOCAL_TARGET", "http://127.0.0.1:8788").strip()
CLOUDFLARED_BIN = os.environ.get("CLOUDFLARED_BIN", "/usr/local/bin/cloudflared").strip()
URL_RE = re.compile(r"(https://[a-zA-Z0-9-]+\.trycloudflare\.com)")


def _atomic_write_url(url: str) -> None:
    os.makedirs(os.path.dirname(URL_FILE), exist_ok=True)
    tmp = f"{URL_FILE}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(url.strip() + "\n")
    os.replace(tmp, URL_FILE)


def main() -> int:
    os.makedirs(os.path.dirname(URL_FILE), exist_ok=True)
    try:
        if os.path.exists(URL_FILE):
            os.remove(URL_FILE)
    except Exception:
        pass

    cmd = [CLOUDFLARED_BIN, "tunnel", "--no-autoupdate", "--url", TARGET_URL]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )

    def _forward_sig(signum, _frame):
        try:
            proc.terminate()
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _forward_sig)
    signal.signal(signal.SIGINT, _forward_sig)

    saved_url = ""
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        m = URL_RE.search(line)
        if m:
            found = m.group(1).strip()
            if found and found != saved_url:
                saved_url = found
                _atomic_write_url(saved_url)
                print(f"[cloudflared-live-quotes] active tunnel URL saved: {saved_url}", flush=True)

    return int(proc.wait())


if __name__ == "__main__":
    sys.exit(main())
