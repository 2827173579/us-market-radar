# -*- coding: utf-8 -*-
"""
ZenoView 白名单与赞助管理桌面助手 (Windows / macOS / Linux Python Tkinter)
三合一管理：
  1. 大师课白名单 (Supabase public.masterclass_whitelist)
  2. AI 画图无限次白名单 (迪拜 VPS 127.0.0.1:8789/api/admin/ai_whitelist via SSH)
  3. 网站鸣谢赞助名单 (Supabase public.public_sponsors)

安全原则：
- 零第三方库依赖（仅 Python 标准库 + tkinter + 本机 OpenSSH）；
- Supabase service_role 密钥仅保存在当前系统用户目录 ~/.zenoview_admin_secret.json，绝不写入仓库目录；
- 所有操作均带有智能整段文本邮箱正则提取（直接粘贴 Discord 聊天记录即可抓出全部邮箱）。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except Exception:  # pragma: no cover
    tk = None  # type: ignore
    ttk = None  # type: ignore
    messagebox = None  # type: ignore

DEFAULT_SUPABASE_URL = "https://oiaweiwxwnuvhyfpsvab.supabase.co"
DEFAULT_SSH_HOST = "ubuntu@193.123.76.138"
DEFAULT_SSH_KEY = str(Path.home() / ".ssh" / "oracle_dubai.key")
SECRET_CONFIG_PATH = Path.home() / ".zenoview_admin_secret.json"

EMAIL_EXTRACT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def extract_emails_from_text(raw: str) -> List[str]:
    """从任意混杂文本（如 Discord 聊天截图文字/微信消息）中提取去重且小写归一的邮箱列表。"""
    seen = set()
    out: List[str] = []
    for m in EMAIL_EXTRACT_RE.findall(str(raw or "")):
        em = m.strip().lower()
        if em and len(em) <= 120 and em not in seen:
            seen.add(em)
            out.append(em)
    return out


def load_local_config() -> Dict[str, str]:
    cfg = {
        "supabase_url": DEFAULT_SUPABASE_URL,
        "supabase_service_role_key": "",
        "ssh_host": DEFAULT_SSH_HOST,
        "ssh_key": DEFAULT_SSH_KEY,
    }
    try:
        if SECRET_CONFIG_PATH.exists():
            raw = json.loads(SECRET_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in list(cfg.keys()):
                    val = str(raw.get(k) or "").strip()
                    if val:
                        cfg[k] = val
    except Exception:
        pass
    return cfg


def save_local_config(cfg: Dict[str, str]) -> None:
    SECRET_CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


class SupabaseAdminClient:
    """直连 Supabase PostgREST 管理 masterclass_whitelist 与 public_sponsors。"""

    def __init__(self, supabase_url: str, service_role_key: str) -> None:
        self.base = supabase_url.rstrip("/")
        self.key = service_role_key.strip()

    def _request(
        self,
        method: str,
        path_with_query: str,
        body: Optional[Any] = None,
        prefer: str = "return=representation",
    ) -> Any:
        if not self.key:
            raise RuntimeError("请先在上方保存一次 Supabase service_role 密钥（仅存本机，永久有效）")
        url = f"{self.base}/rest/v1/{path_with_query.lstrip('/')}"
        headers = {
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Accept": "application/json",
        }
        data: Optional[bytes] = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        if prefer:
            headers["Prefer"] = prefer
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8", errors="replace").strip()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Supabase HTTP {e.code}: {err_body[:240]}") from e

    def list_masterclass(self) -> List[Dict[str, Any]]:
        rows = self._request(
            "GET",
            "masterclass_whitelist?select=email,note,is_active,created_at&order=created_at.desc,email.asc&limit=500",
            prefer="",
        )
        return rows if isinstance(rows, list) else []

    def add_masterclass(self, emails: List[str], note: str = "大师课白名单") -> int:
        clean_note = (note or "大师课白名单").strip()[:120]
        payload = [{"email": em, "note": clean_note, "is_active": True} for em in emails]
        if not payload:
            return 0
        self._request(
            "POST",
            "masterclass_whitelist?on_conflict=email",
            body=payload,
            prefer="resolution=merge-duplicates,return=minimal",
        )
        return len(payload)

    def toggle_masterclass(self, email: str, is_active: bool) -> None:
        q = urllib.parse.quote(email, safe="")
        self._request(
            "PATCH",
            f"masterclass_whitelist?email=eq.{q}",
            body={"is_active": bool(is_active)},
            prefer="return=minimal",
        )

    def delete_masterclass(self, email: str) -> None:
        q = urllib.parse.quote(email, safe="")
        self._request(
            "DELETE",
            f"masterclass_whitelist?email=eq.{q}",
            prefer="return=minimal",
        )

    def list_sponsors(self) -> List[Dict[str, Any]]:
        rows = self._request(
            "GET",
            "public_sponsors?select=id,donor_id,platform,amount_text,donated_at,note,is_visible,created_at&order=donated_at.desc,created_at.desc&limit=300",
            prefer="",
        )
        return rows if isinstance(rows, list) else []

    def add_sponsor(
        self,
        donor_id: str,
        platform: str,
        amount_text: str,
        donated_at: str,
        note: str = "",
    ) -> None:
        self._request(
            "POST",
            "public_sponsors",
            body={
                "donor_id": donor_id.strip()[:64],
                "platform": platform if platform in ("Discord", "X", "其他", "匿名") else "Discord",
                "amount_text": amount_text.strip()[:32],
                "donated_at": donated_at.strip() or date.today().isoformat(),
                "note": note.strip()[:120],
                "is_visible": True,
            },
            prefer="return=minimal",
        )

    def toggle_sponsor(self, row_id: str, is_visible: bool) -> None:
        q = urllib.parse.quote(row_id, safe="")
        self._request(
            "PATCH",
            f"public_sponsors?id=eq.{q}",
            body={"is_visible": bool(is_visible)},
            prefer="return=minimal",
        )

    def delete_sponsor(self, row_id: str) -> None:
        q = urllib.parse.quote(row_id, safe="")
        self._request(
            "DELETE",
            f"public_sponsors?id=eq.{q}",
            prefer="return=minimal",
        )


class DubaiAiAdminClient:
    """通过本机 SSH 密钥直连迪拜 127.0.0.1:8789/api/admin/ai_whitelist，免密码免重启即时生效。"""

    def __init__(self, ssh_host: str, ssh_key: str) -> None:
        self.ssh_host = ssh_host.strip() or DEFAULT_SSH_HOST
        self.ssh_key = ssh_key.strip() or DEFAULT_SSH_KEY

    def _run_remote_api(self, method: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        key_path = Path(self.ssh_key)
        if not key_path.exists():
            raise RuntimeError(f"未找到 SSH 私钥：{key_path}")
        if method == "GET":
            remote_py = (
                "python3 -c \"import urllib.request; "
                "print(urllib.request.urlopen('http://127.0.0.1:8789/api/admin/ai_whitelist', timeout=10).read().decode('utf-8'))\""
            )
            stdin_bytes = None
        else:
            remote_py = (
                "python3 -c \"import sys,urllib.request; body=sys.stdin.buffer.read(); "
                "req=urllib.request.Request('http://127.0.0.1:8789/api/admin/ai_whitelist', data=body, "
                "headers={'Content-Type':'application/json'}, method='POST'); "
                "print(urllib.request.urlopen(req, timeout=10).read().decode('utf-8'))\""
            )
            stdin_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")

        cmd = [
            "ssh",
            "-i",
            str(key_path),
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            self.ssh_host,
            remote_py,
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=20,
            creationflags=creationflags,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            raise RuntimeError(stderr or stdout or f"SSH exited with {proc.returncode}")
        return json.loads(stdout)

    def list_ai(self) -> List[Dict[str, Any]]:
        doc = self._run_remote_api("GET")
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def add_ai(self, emails: List[str], note: str = "AI画图白名单") -> List[Dict[str, Any]]:
        doc = self._run_remote_api("POST", {"action": "add", "emails": emails, "note": note})
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def toggle_ai(self, email: str, is_active: bool) -> List[Dict[str, Any]]:
        doc = self._run_remote_api("POST", {"action": "toggle", "email": email, "is_active": bool(is_active)})
        items = doc.get("items")
        return items if isinstance(items, list) else []

    def delete_ai(self, email: str) -> List[Dict[str, Any]]:
        doc = self._run_remote_api("POST", {"action": "delete", "email": email})
        items = doc.get("items")
        return items if isinstance(items, list) else []


class WhitelistManagerApp:
    """ZenoView 暗黑桌面端白名单管理工具 GUI。"""

    BG_DARK = "#0D1117"
    BG_CARD = "#161B22"
    BG_INPUT = "#0B1016"
    FG_TEXT = "#E6EDF3"
    FG_MUTED = "#8B949E"
    ACCENT = "#10B981"
    BORDER = "#30363D"

    def __init__(self, root: "tk.Tk") -> None:
        self.root = root
        self.root.title("ZenoView 后台白名单 & 赞助管理助手")
        self.root.geometry("920x720")
        self.root.minsize(780, 600)
        self.root.configure(bg=self.BG_DARK)

        self.cfg = load_local_config()
        self.mc_rows: List[Dict[str, Any]] = []
        self.ai_rows: List[Dict[str, Any]] = []
        self.sp_rows: List[Dict[str, Any]] = []

        self._setup_styles()
        self._build_ui()
        self.root.after(150, self._initial_load)

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TNotebook", background=self.BG_DARK, borderwidth=0)
        style.configure("TNotebook.Tab", background=self.BG_CARD, foreground=self.FG_MUTED, padding=(14, 7), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("TNotebook.Tab", background=[("selected", "#1F2937")], foreground=[("selected", self.ACCENT)])
        style.configure("Treeview", background=self.BG_INPUT, foreground=self.FG_TEXT, fieldbackground=self.BG_INPUT, rowheight=26, font=("Consolas", 10))
        style.configure("Treeview.Heading", background=self.BG_CARD, foreground=self.FG_TEXT, font=("Microsoft YaHei UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#1D4ED8")])

    def _sb_client(self) -> SupabaseAdminClient:
        return SupabaseAdminClient(self.cfg["supabase_url"], self.cfg["supabase_service_role_key"])

    def _ai_client(self) -> DubaiAiAdminClient:
        return DubaiAiAdminClient(self.cfg["ssh_host"], self.cfg["ssh_key"])

    def _build_ui(self) -> None:
        # Top header bar
        hdr = tk.Frame(self.root, bg=self.BG_CARD, highlightbackground=self.BORDER, highlightthickness=1)
        hdr.pack(fill="x", padx=12, pady=(10, 6))

        tk.Label(
            hdr,
            text="ZenoView 后台三合一白名单管理助手",
            bg=self.BG_CARD,
            fg=self.FG_TEXT,
            font=("Microsoft YaHei UI", 13, "bold"),
        ).pack(side="left", padx=12, pady=8)

        tk.Button(
            hdr,
            text="生成桌面快捷方式",
            command=self._create_desktop_shortcut,
            bg="#21262D",
            fg=self.FG_TEXT,
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="right", padx=(4, 10), pady=8)

        tk.Button(
            hdr,
            text="打开网页版 (zenoview.app)",
            command=lambda: webbrowser.open("https://zenoview.app"),
            bg="#21262D",
            fg=self.ACCENT,
            relief="flat",
            padx=10,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="right", padx=4, pady=8)

        # Supabase Secret Config Bar (only needed for Masterclass & Sponsors)
        cfg_bar = tk.Frame(self.root, bg=self.BG_CARD, highlightbackground=self.BORDER, highlightthickness=1)
        cfg_bar.pack(fill="x", padx=12, pady=(0, 6))

        self.cfg_status_lbl = tk.Label(
            cfg_bar,
            text="",
            bg=self.BG_CARD,
            fg=self.FG_MUTED,
            font=("Microsoft YaHei UI", 9),
        )
        self.cfg_status_lbl.pack(side="left", padx=10, pady=6)

        tk.Button(
            cfg_bar,
            text="1. 打开 Supabase 密钥页",
            command=lambda: webbrowser.open("https://supabase.com/dashboard/project/oiaweiwxwnuvhyfpsvab/settings/api"),
            bg="#21262D",
            fg="#60A5FA",
            relief="flat",
            padx=8,
            pady=3,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side="left", padx=4, pady=6)

        self.sb_key_var = tk.StringVar(value=self.cfg.get("supabase_service_role_key", ""))
        tk.Entry(
            cfg_bar,
            textvariable=self.sb_key_var,
            show="*",
            width=26,
            bg=self.BG_INPUT,
            fg=self.FG_TEXT,
            insertbackground=self.FG_TEXT,
            relief="solid",
            bd=1,
        ).pack(side="left", padx=6, pady=6)

        tk.Button(
            cfg_bar,
            text="2. 保存 service_role 密钥",
            command=self._save_sb_key,
            bg="#059669",
            fg="#FFFFFF",
            relief="flat",
            padx=10,
            pady=3,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left", padx=4, pady=6)

        self._refresh_cfg_label()

        # Notebook tabs
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=12, pady=(2, 6))

        self.tab_mc = tk.Frame(self.nb, bg=self.BG_DARK)
        self.tab_ai = tk.Frame(self.nb, bg=self.BG_DARK)
        self.tab_sp = tk.Frame(self.nb, bg=self.BG_DARK)

        self.nb.add(self.tab_mc, text="  🎓 大师课白名单  ")
        self.nb.add(self.tab_ai, text="  ✨ AI 画图无限白名单  ")
        self.nb.add(self.tab_sp, text="  ☕ 鸣谢赞助名单  ")

        self._build_email_tab(
            parent=self.tab_mc,
            kind="mc",
            default_note="大师课白名单",
            add_btn_text="批量加入大师课白名单",
            on_refresh=self._refresh_mc,
            on_add=self._add_mc,
            on_toggle=self._toggle_mc,
            on_delete=self._delete_mc,
        )
        self._build_email_tab(
            parent=self.tab_ai,
            kind="ai",
            default_note="AI画图白名单",
            add_btn_text="批量加入 AI 白名单（免重启立即生效）",
            on_refresh=self._refresh_ai,
            on_add=self._add_ai,
            on_toggle=self._toggle_ai,
            on_delete=self._delete_ai,
        )
        self._build_sponsors_tab(self.tab_sp)

        # Status Bar
        self.status_var = tk.StringVar(value="就绪：AI 画图白名单直连迪拜即开即用；大师课/赞助名单保存一次 service_role 密钥后永久可用。")
        tk.Label(
            self.root,
            textvariable=self.status_var,
            anchor="w",
            bg=self.BG_CARD,
            fg=self.ACCENT,
            padx=12,
            pady=6,
            font=("Microsoft YaHei UI", 9),
        ).pack(fill="x", padx=12, pady=(0, 10))

    def _refresh_cfg_label(self) -> None:
        has_key = bool(self.cfg.get("supabase_service_role_key"))
        if has_key:
            self.cfg_status_lbl.configure(text="Supabase 密钥：已保存在本机", fg=self.ACCENT)
        else:
            self.cfg_status_lbl.configure(text="首次用大师课/赞助管理请填 service_role 密钥：", fg="#FBBF24")

    def _save_sb_key(self) -> None:
        key = self.sb_key_var.get().strip()
        if len(key) < 20:
            messagebox.showwarning("提示", "请输入有效的 Supabase service_role 密钥（在 Project Settings -> API 页面）")
            return
        self.cfg["supabase_service_role_key"] = key
        save_local_config(self.cfg)
        self._refresh_cfg_label()
        self.set_status(f"Supabase 密钥已安全保存至 {SECRET_CONFIG_PATH}，正在刷新列表...")
        self._refresh_mc()
        self._refresh_sp()

    def _create_desktop_shortcut(self) -> None:
        try:
            root_dir = Path(__file__).resolve().parent.parent
            bat_path = root_dir / "ZenoView白名单助手.bat"
            desktop = Path.home() / "Desktop"
            lnk_path = desktop / "ZenoView白名单助手.lnk"
            ps_script = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$sc = $ws.CreateShortcut('{str(lnk_path)}'); "
                f"$sc.TargetPath = '{str(bat_path)}'; "
                f"$sc.WorkingDirectory = '{str(root_dir)}'; "
                "$sc.Description = 'ZenoView 三合一白名单管理助手'; "
                "$sc.Save()"
            )
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], check=True, creationflags=creationflags)
            self.set_status(f"已在桌面生成快捷方式：{lnk_path}")
            messagebox.showinfo("成功", f"已在桌面创建快捷方式：\n{lnk_path}")
        except Exception as exc:
            messagebox.showerror("创建失败", str(exc))

    def set_status(self, msg: str, is_err: bool = False) -> None:
        self.status_var.set(msg)

    def _run_bg(self, fn: Callable[[], Any], on_ok: Callable[[Any], None], label: str) -> None:
        self.set_status(f"正在{label}...")

        def worker() -> None:
            try:
                res = fn()
                self.root.after(0, lambda: on_ok(res))
            except Exception as exc:
                err_msg = str(exc)
                self.root.after(0, lambda: self._handle_err(label, err_msg))

        threading.Thread(target=worker, daemon=True).start()

    def _handle_err(self, label: str, err_msg: str) -> None:
        self.set_status(f"{label}失败：{err_msg}", is_err=True)
        messagebox.showerror(f"{label}失败", err_msg)

    def _build_email_tab(
        self,
        parent: "tk.Frame",
        kind: str,
        default_note: str,
        add_btn_text: str,
        on_refresh: Callable[[], None],
        on_add: Callable[[], None],
        on_toggle: Callable[[], None],
        on_delete: Callable[[], None],
    ) -> None:
        box = tk.Frame(parent, bg=self.BG_CARD, highlightbackground=self.BORDER, highlightthickness=1)
        box.pack(fill="x", padx=8, pady=8)

        top_row = tk.Frame(box, bg=self.BG_CARD)
        top_row.pack(fill="x", padx=10, pady=(8, 4))
        tk.Label(
            top_row,
            text="粘贴邮箱或整段 Discord 聊天记录（自动抓出全部 @ 邮箱并去重）：",
            bg=self.BG_CARD,
            fg=self.FG_TEXT,
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")
        count_lbl = tk.Label(top_row, text="已识别 0 个邮箱", bg=self.BG_CARD, fg=self.ACCENT, font=("Microsoft YaHei UI", 9))
        count_lbl.pack(side="right")

        txt = tk.Text(
            box,
            height=4,
            bg=self.BG_INPUT,
            fg=self.FG_TEXT,
            insertbackground=self.FG_TEXT,
            font=("Consolas", 10),
            relief="solid",
            bd=1,
        )
        txt.pack(fill="x", padx=10, pady=4)

        def _update_count(_evt: Any = None) -> None:
            emails = extract_emails_from_text(txt.get("1.0", "end"))
            preview = ", ".join(emails[:4]) + (" ..." if len(emails) > 4 else "")
            count_lbl.configure(text=f"已识别 {len(emails)} 个：{preview}" if emails else "已识别 0 个邮箱")

        txt.bind("<KeyRelease>", _update_count)
        txt.bind("<<Paste>>", lambda _e: self.root.after(20, _update_count))

        btn_row = tk.Frame(box, bg=self.BG_CARD)
        btn_row.pack(fill="x", padx=10, pady=(4, 10))
        tk.Label(btn_row, text="备注：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        note_var = tk.StringVar(value=default_note)
        tk.Entry(btn_row, textvariable=note_var, width=22, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT).pack(side="left", padx=(2, 10))

        tk.Button(
            btn_row,
            text=add_btn_text,
            command=on_add,
            bg="#059669",
            fg="#FFFFFF",
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")

        # Filter + action toolbar
        bar = tk.Frame(parent, bg=self.BG_DARK)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        tk.Label(bar, text="搜索：", bg=self.BG_DARK, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        q_var = tk.StringVar()
        q_entry = tk.Entry(bar, textvariable=q_var, width=28, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT)
        q_entry.pack(side="left", padx=4)

        summary_lbl = tk.Label(bar, text="共 0 条", bg=self.BG_DARK, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9))
        summary_lbl.pack(side="left", padx=10)

        tk.Button(bar, text="删除选中", command=on_delete, bg="#991B1B", fg="#FFFFFF", relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)
        tk.Button(bar, text="启用/停用选中", command=on_toggle, bg="#1F2937", fg=self.FG_TEXT, relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)
        tk.Button(bar, text="刷新列表", command=on_refresh, bg="#1F2937", fg=self.ACCENT, relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)

        # Treeview
        tree_wrap = tk.Frame(parent, bg=self.BG_DARK)
        tree_wrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        cols = ("email", "status", "note", "created")
        tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", selectmode="browse")
        tree.heading("email", text="邮箱")
        tree.heading("status", text="状态")
        tree.heading("note", text="备注")
        tree.heading("created", text="添加时间")
        tree.column("email", width=290)
        tree.column("status", width=100, anchor="center")
        tree.column("note", width=230)
        tree.column("created", width=180)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        q_var.trace_add("write", lambda *_: self._render_email_tree(kind))

        setattr(self, f"{kind}_txt", txt)
        setattr(self, f"{kind}_count_lbl", count_lbl)
        setattr(self, f"{kind}_note_var", note_var)
        setattr(self, f"{kind}_q_var", q_var)
        setattr(self, f"{kind}_summary_lbl", summary_lbl)
        setattr(self, f"{kind}_tree", tree)

    def _build_sponsors_tab(self, parent: "tk.Frame") -> None:
        box = tk.Frame(parent, bg=self.BG_CARD, highlightbackground=self.BORDER, highlightthickness=1)
        box.pack(fill="x", padx=8, pady=8)

        r1 = tk.Frame(box, bg=self.BG_CARD)
        r1.pack(fill="x", padx=10, pady=(10, 4))

        tk.Label(r1, text="赞助者ID：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.sp_donor_var = tk.StringVar()
        tk.Entry(r1, textvariable=self.sp_donor_var, width=18, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT).pack(side="left", padx=(2, 10))

        tk.Label(r1, text="平台：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.sp_plat_var = tk.StringVar(value="Discord")
        ttk.Combobox(r1, textvariable=self.sp_plat_var, values=["Discord", "X", "其他", "匿名"], width=9, state="readonly").pack(side="left", padx=(2, 10))

        tk.Label(r1, text="金额：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.sp_amt_var = tk.StringVar(value="20 USDT")
        tk.Entry(r1, textvariable=self.sp_amt_var, width=14, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT).pack(side="left", padx=(2, 10))

        tk.Label(r1, text="日期：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.sp_date_var = tk.StringVar(value=date.today().isoformat())
        tk.Entry(r1, textvariable=self.sp_date_var, width=12, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT).pack(side="left", padx=(2, 4))

        r2 = tk.Frame(box, bg=self.BG_CARD)
        r2.pack(fill="x", padx=10, pady=(4, 10))
        tk.Label(r2, text="留言备注：", bg=self.BG_CARD, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.sp_note_var = tk.StringVar()
        tk.Entry(r2, textvariable=self.sp_note_var, width=42, bg=self.BG_INPUT, fg=self.FG_TEXT, insertbackground=self.FG_TEXT).pack(side="left", padx=(2, 10))
        tk.Button(
            r2,
            text="添加到网站鸣谢名单",
            command=self._add_sp,
            bg="#D97706",
            fg="#FFFFFF",
            relief="flat",
            padx=12,
            pady=4,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9, "bold"),
        ).pack(side="left")

        bar = tk.Frame(parent, bg=self.BG_DARK)
        bar.pack(fill="x", padx=8, pady=(0, 4))
        self.sp_summary_lbl = tk.Label(bar, text="共 0 条赞助记录", bg=self.BG_DARK, fg=self.FG_MUTED, font=("Microsoft YaHei UI", 9))
        self.sp_summary_lbl.pack(side="left")
        tk.Button(bar, text="删除选中", command=self._delete_sp, bg="#991B1B", fg="#FFFFFF", relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)
        tk.Button(bar, text="显示/隐藏选中", command=self._toggle_sp, bg="#1F2937", fg=self.FG_TEXT, relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)
        tk.Button(bar, text="刷新列表", command=self._refresh_sp, bg="#1F2937", fg=self.ACCENT, relief="flat", padx=9, pady=3, cursor="hand2").pack(side="right", padx=3)

        tree_wrap = tk.Frame(parent, bg=self.BG_DARK)
        tree_wrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        cols = ("id", "donor_id", "platform", "amount", "date", "visible", "note")
        self.sp_tree = ttk.Treeview(tree_wrap, columns=cols, show="headings", selectmode="browse")
        self.sp_tree.heading("id", text="ID")
        self.sp_tree.heading("donor_id", text="赞助者")
        self.sp_tree.heading("platform", text="平台")
        self.sp_tree.heading("amount", text="金额")
        self.sp_tree.heading("date", text="日期")
        self.sp_tree.heading("visible", text="状态")
        self.sp_tree.heading("note", text="备注")
        self.sp_tree.column("id", width=0, stretch=False)
        self.sp_tree.column("donor_id", width=160)
        self.sp_tree.column("platform", width=80, anchor="center")
        self.sp_tree.column("amount", width=110)
        self.sp_tree.column("date", width=105, anchor="center")
        self.sp_tree.column("visible", width=80, anchor="center")
        self.sp_tree.column("note", width=260)
        sb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.sp_tree.yview)
        self.sp_tree.configure(yscrollcommand=sb.set)
        self.sp_tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _initial_load(self) -> None:
        self._refresh_ai()
        if self.cfg.get("supabase_service_role_key"):
            self._refresh_mc()
            self._refresh_sp()

    def _render_email_tree(self, kind: str) -> None:
        rows = self.mc_rows if kind == "mc" else self.ai_rows
        tree: "ttk.Treeview" = getattr(self, f"{kind}_tree")
        q = getattr(self, f"{kind}_q_var").get().strip().lower()
        summary_lbl: "tk.Label" = getattr(self, f"{kind}_summary_lbl")

        for item in tree.get_children():
            tree.delete(item)

        active_cnt = sum(1 for r in rows if r.get("is_active"))
        summary_lbl.configure(text=f"共 {len(rows)} 条 · 激活 {active_cnt} 条")

        for r in rows:
            em = str(r.get("email") or "")
            note = str(r.get("note") or "")
            if q and q not in em.lower() and q not in note.lower():
                continue
            if r.get("is_builtin"):
                st_txt = "内置永久"
            else:
                st_txt = "已激活" if r.get("is_active") else "已停用"
            created = str(r.get("created_at") or "")[:19].replace("T", " ")
            tree.insert("", "end", values=(em, st_txt, note, created))

    def _refresh_mc(self) -> None:
        def _done(rows: List[Dict[str, Any]]) -> None:
            self.mc_rows = rows
            self._render_email_tree("mc")
            self.set_status(f"大师课白名单已刷新：共 {len(rows)} 条")

        self._run_bg(lambda: self._sb_client().list_masterclass(), _done, "加载大师课白名单")

    def _add_mc(self) -> None:
        txt: "tk.Text" = self.mc_txt  # type: ignore[attr-defined]
        emails = extract_emails_from_text(txt.get("1.0", "end"))
        if not emails:
            messagebox.showwarning("未识别到邮箱", "请先粘贴至少一个有效邮箱地址")
            return
        note = self.mc_note_var.get().strip() or "大师课白名单"  # type: ignore[attr-defined]

        def _done(cnt: int) -> None:
            txt.delete("1.0", "end")
            self.mc_count_lbl.configure(text="已识别 0 个邮箱")  # type: ignore[attr-defined]
            self.set_status(f"已批量写入 {cnt} 个大师课白名单邮箱")
            self._refresh_mc()

        self._run_bg(lambda: self._sb_client().add_masterclass(emails, note=note), _done, "写入大师课白名单")

    def _selected_email(self, kind: str) -> Optional[Tuple[str, Dict[str, Any]]]:
        tree: "ttk.Treeview" = getattr(self, f"{kind}_tree")
        sel = tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先在下方列表选中一行")
            return None
        em = str(tree.item(sel[0], "values")[0])
        rows = self.mc_rows if kind == "mc" else self.ai_rows
        row = next((r for r in rows if str(r.get("email")) == em), {})
        return em, row

    def _toggle_mc(self) -> None:
        picked = self._selected_email("mc")
        if not picked:
            return
        em, row = picked
        nxt = not bool(row.get("is_active", True))
        self._run_bg(lambda: self._sb_client().toggle_masterclass(em, nxt), lambda _r: self._refresh_mc(), "切换大师课状态")

    def _delete_mc(self) -> None:
        picked = self._selected_email("mc")
        if not picked:
            return
        em, _ = picked
        if not messagebox.askyesno("确认删除", f"确定从大师课白名单移除 {em} 吗？"):
            return
        self._run_bg(lambda: self._sb_client().delete_masterclass(em), lambda _r: self._refresh_mc(), "删除大师课邮箱")

    def _refresh_ai(self) -> None:
        def _done(rows: List[Dict[str, Any]]) -> None:
            self.ai_rows = rows
            self._render_email_tree("ai")
            self.set_status(f"AI 画图白名单已刷新：共 {len(rows)} 条（免重启即时生效）")

        self._run_bg(lambda: self._ai_client().list_ai(), _done, "加载 AI 画图白名单")

    def _add_ai(self) -> None:
        txt: "tk.Text" = self.ai_txt  # type: ignore[attr-defined]
        emails = extract_emails_from_text(txt.get("1.0", "end"))
        if not emails:
            messagebox.showwarning("未识别到邮箱", "请先粘贴至少一个有效邮箱地址")
            return
        note = self.ai_note_var.get().strip() or "AI画图白名单"  # type: ignore[attr-defined]

        def _done(rows: List[Dict[str, Any]]) -> None:
            txt.delete("1.0", "end")
            self.ai_count_lbl.configure(text="已识别 0 个邮箱")  # type: ignore[attr-defined]
            self.ai_rows = rows
            self._render_email_tree("ai")
            self.set_status(f"已将 {len(emails)} 个邮箱加入 AI 画图无限白名单（已立即生效）")

        self._run_bg(lambda: self._ai_client().add_ai(emails, note=note), _done, "写入 AI 白名单")

    def _toggle_ai(self) -> None:
        picked = self._selected_email("ai")
        if not picked:
            return
        em, row = picked
        if row.get("is_builtin"):
            messagebox.showinfo("提示", "系统内置白名单不可停用")
            return
        nxt = not bool(row.get("is_active", True))

        def _done(rows: List[Dict[str, Any]]) -> None:
            self.ai_rows = rows
            self._render_email_tree("ai")
            self.set_status(f"{em} AI 白名单状态已更新")

        self._run_bg(lambda: self._ai_client().toggle_ai(em, nxt), _done, "切换 AI 白名单状态")

    def _delete_ai(self) -> None:
        picked = self._selected_email("ai")
        if not picked:
            return
        em, row = picked
        if row.get("is_builtin"):
            messagebox.showinfo("提示", "系统内置白名单不可删除")
            return
        if not messagebox.askyesno("确认删除", f"确定移除 {em} 的 AI 画图无限次权限吗？"):
            return

        def _done(rows: List[Dict[str, Any]]) -> None:
            self.ai_rows = rows
            self._render_email_tree("ai")
            self.set_status(f"已从 AI 白名单移除 {em}")

        self._run_bg(lambda: self._ai_client().delete_ai(em), _done, "删除 AI 白名单邮箱")

    def _refresh_sp(self) -> None:
        def _done(rows: List[Dict[str, Any]]) -> None:
            self.sp_rows = rows
            for item in self.sp_tree.get_children():
                self.sp_tree.delete(item)
            vis_cnt = sum(1 for r in rows if r.get("is_visible"))
            self.sp_summary_lbl.configure(text=f"共 {len(rows)} 条 · 展示中 {vis_cnt} 条")
            for r in rows:
                self.sp_tree.insert(
                    "",
                    "end",
                    values=(
                        str(r.get("id") or ""),
                        str(r.get("donor_id") or ""),
                        str(r.get("platform") or ""),
                        str(r.get("amount_text") or ""),
                        str(r.get("donated_at") or ""),
                        "展示中" if r.get("is_visible") else "已隐藏",
                        str(r.get("note") or ""),
                    ),
                )
            self.set_status(f"网站鸣谢赞助名单已刷新：共 {len(rows)} 条")

        self._run_bg(lambda: self._sb_client().list_sponsors(), _done, "加载赞助名单")

    def _add_sp(self) -> None:
        donor = self.sp_donor_var.get().strip()
        amt = self.sp_amt_var.get().strip()
        if not donor or not amt:
            messagebox.showwarning("提示", "请填写赞助者 ID 与赞助金额")
            return
        plat = self.sp_plat_var.get().strip() or "Discord"
        dt = self.sp_date_var.get().strip() or date.today().isoformat()
        note = self.sp_note_var.get().strip()

        def _done(_r: Any) -> None:
            self.sp_donor_var.set("")
            self.sp_note_var.set("")
            self.set_status(f"已新增赞助鸣谢：{donor} ({amt})")
            self._refresh_sp()

        self._run_bg(lambda: self._sb_client().add_sponsor(donor, plat, amt, dt, note), _done, "添加赞助记录")

    def _toggle_sp(self) -> None:
        sel = self.sp_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中一条赞助记录")
            return
        rid = str(self.sp_tree.item(sel[0], "values")[0])
        row = next((r for r in self.sp_rows if str(r.get("id")) == rid), {})
        nxt = not bool(row.get("is_visible", True))
        self._run_bg(lambda: self._sb_client().toggle_sponsor(rid, nxt), lambda _r: self._refresh_sp(), "切换赞助展示状态")

    def _delete_sp(self) -> None:
        sel = self.sp_tree.selection()
        if not sel:
            messagebox.showinfo("提示", "请先选中一条赞助记录")
            return
        vals = self.sp_tree.item(sel[0], "values")
        rid, donor = str(vals[0]), str(vals[1])
        if not messagebox.askyesno("确认删除", f"确定删除赞助记录 {donor} 吗？"):
            return
        self._run_bg(lambda: self._sb_client().delete_sponsor(rid), lambda _r: self._refresh_sp(), "删除赞助记录")


def main() -> int:
    if tk is None:
        print("tkinter is not available in this Python environment.", file=sys.stderr)
        return 1
    root = tk.Tk()
    WhitelistManagerApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
