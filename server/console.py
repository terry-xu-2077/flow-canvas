"""Desktop control panel: runs the web service in-process and shows usage, server state, users, running tasks and the log.

    python -m server.console        (TerryFlow.bat / TerryFlow.pyw start it)
    python -m server.main           (headless, plain uvicorn log)
"""
from __future__ import annotations

import dataclasses
import importlib
import logging
import logging.handlers
import queue
import re
import sqlite3
import sys
import threading
import time
import tkinter as tk
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk
import httpx
import uvicorn

from .app import create_app
from . import cleanup
from .config import ROOT, SIZE_ORDER, Settings, load_settings

BG, CARD, EDGE = "#242424", "#2d2d2d", "#3a3a3a"
TEXT, DIM = "#e6e6e6", "#8d8d8d"
OK, WARN, BAD, ACCENT = "#5fd38d", "#e6b84f", "#ef6a6a", "#7aa7ff"

LOG_LIMIT = 1500
NOISE = re.compile(r'"(GET|PUT|HEAD) /api/(usage|jobs|boards|assets|me|models|audio/models|users|health)[^"]*" 200')


SOURCE_TILES = (("flow", "Flow"), ("chatgpt", "ChatGPT"), ("xyq", "小云雀"), ("libtv", "LibTV"), ("lovart", "Lovart"))


def _reload_backend() -> None:
    """Reload backend modules in dependency order so clicking '重启服务' picks up Python code changes."""
    global create_app, cleanup, load_settings
    order = (
        "server.config", "server.errors", "server.rules", "server.db", "server.assets",
        "server.cleanup", "server.gateway", "server.audio_client", "server.upscale_client",
        "server.comfy_workflows", "server.comfy", "server.boards_io", "server.jobs", "server.app",
    )
    for mod_name in order:
        mod = sys.modules.get(mod_name)
        if mod is not None:
            importlib.reload(mod)
    if "server.app" in sys.modules:
        create_app = sys.modules["server.app"].create_app
    if "server.cleanup" in sys.modules:
        cleanup = sys.modules["server.cleanup"]
    if "server.config" in sys.modules:
        load_settings = sys.modules["server.config"].load_settings


class ServerThread:
    """uvicorn in a background thread that can be stopped and started again."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None
        self.started = 0.0
        self.error = ""

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive() and self.server and self.server.started)

    @property
    def alive(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self) -> None:
        if self.alive:
            return
        self.error = ""
        s = self.settings
        cfg = uvicorn.Config(create_app(s), host=s.host, port=s.port, log_config=None, log_level="info")
        self.server = uvicorn.Server(cfg)
        self.server.install_signal_handlers = lambda: None  # only the main thread may own signals

        def run() -> None:
            try:
                self.started = time.time()
                self.server.run()  # type: ignore[union-attr]
            except BaseException as exc:  # port in use etc.
                self.error = f"{type(exc).__name__}: {exc}"
                logging.getLogger("uvicorn.error").error("服务启动失败：%s", self.error)

        self.thread = threading.Thread(target=run, name="uvicorn", daemon=True)
        self.thread.start()

    def stop(self, timeout: float = 15.0) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout)


def setup_logging(q: "queue.Queue[tuple[int, str]]") -> None:
    class ToQueue(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            try:
                q.put((record.levelno, self.format(record)))
            except Exception:
                pass

    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")
    (ROOT / "logs").mkdir(exist_ok=True)
    file = logging.handlers.RotatingFileHandler(ROOT / "logs" / "server.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    file.setFormatter(fmt)
    live = ToQueue()
    live.setFormatter(fmt)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "server"):
        lg = logging.getLogger(name)
        lg.handlers = [file, live]
        lg.setLevel(logging.INFO)
        lg.propagate = False


def fmt_duration(sec: float) -> str:
    sec = int(max(0, sec))
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}小时{m:02d}分" if h else f"{m}分{s:02d}秒" if m else f"{s}秒"


class Stat(ctk.CTkFrame):
    def __init__(self, master, title: str):
        super().__init__(master, fg_color=CARD, corner_radius=10, border_width=1, border_color=EDGE)
        ctk.CTkLabel(self, text=title, text_color=DIM, font=("Microsoft YaHei UI", 12)).pack(anchor="w", padx=14, pady=(10, 0))
        self.value = ctk.CTkLabel(self, text="–", text_color=TEXT, font=("Microsoft YaHei UI", 24, "bold"))
        self.value.pack(anchor="w", padx=14)
        self.sub = ctk.CTkLabel(self, text="", text_color=DIM, font=("Microsoft YaHei UI", 11))
        self.sub.pack(anchor="w", padx=14, pady=(0, 10))

    def set(self, value: str, sub: str = "", color: str = TEXT) -> None:
        self.value.configure(text=value, text_color=color)
        self.sub.configure(text=sub)


class Console:
    def __init__(self) -> None:
        self.settings = load_settings()
        self.logq: "queue.Queue[tuple[int, str]]" = queue.Queue()
        setup_logging(self.logq)
        self.server = ServerThread(self.settings)
        self.cloud: dict = {"health": None, "ext": None, "error": "", "balances": [], "tasks": []}
        ctk.set_appearance_mode("Dark")
        try:   # own taskbar identity: without it the window is grouped under pythonw.exe and shows its icon
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("TerryFlow.Console")
        except Exception:
            pass
        self.root = ctk.CTk(fg_color=BG)
        self.set_icon(self.root)
        self.hide_noise = tk.BooleanVar(value=True)
        self.root.title("Terry Flow 控制台")
        self.root.geometry("1080x760")
        self.root.minsize(900, 700)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.build()
        self.server.start()
        threading.Thread(target=self.cloud_loop, daemon=True).start()
        threading.Thread(target=self.cloud_credit_loop, daemon=True).start()
        self.root.after(200, self.pump_log)
        self.root.after(300, self.refresh)

    ICON = Path(__file__).resolve().parent.parent / "assets" / "TerryFlow.ico"

    def set_icon(self, win) -> None:
        """Window + taskbar icon. customtkinter installs its own icon ~200 ms after creating a window, so ours goes on after that."""
        if not self.ICON.exists():
            return

        def apply() -> None:
            try:
                win.iconbitmap(str(self.ICON))
            except Exception:
                pass
        apply()
        win.after(300, apply)

    # ---- layout
    def build(self) -> None:
        r = self.root
        r.grid_columnconfigure(0, weight=1)
        r.grid_rowconfigure(3, weight=3)
        r.grid_rowconfigure(4, weight=2)

        top = ctk.CTkFrame(r, fg_color="transparent")
        top.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        ctk.CTkLabel(top, text="Terry Flow", font=("Microsoft YaHei UI", 20, "bold"), text_color=TEXT).pack(side="left")
        for text, cmd in (("设置", self.open_settings), ("清理回收站", self.clean_assets), ("清空日志", self.clear_log), ("重启服务", self.restart), ("打开网页", self.open_web)):
            ctk.CTkButton(top, text=text, width=96 if len(text) > 4 else 84, height=30, fg_color=CARD, hover_color=EDGE, border_width=1, border_color=EDGE,
                          text_color=TEXT, command=cmd).pack(side="right", padx=(8, 0))

        cards = ctk.CTkFrame(r, fg_color="transparent")
        cards.grid(row=1, column=0, sticky="ew", padx=16)
        self.stats = {k: Stat(cards, t) for k, t in (("server", "服务器"), ("cloud", "聚合API"), ("jobs", "进行中的任务"),
                                                     ("ctasks", "今日完成"))}
        for i, s in enumerate(self.stats.values()):
            cards.grid_columnconfigure(i, weight=1, uniform="c")
            s.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))

        # second row: one tile per source behind the aggregation API
        cards2 = ctk.CTkFrame(r, fg_color="transparent")
        cards2.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 0))
        src_stats = {k: Stat(cards2, t) for k, t in SOURCE_TILES}
        for i, s in enumerate(src_stats.values()):
            cards2.grid_columnconfigure(i, weight=1, uniform="c")
            s.grid(row=0, column=i, sticky="nsew", padx=(0 if i == 0 else 8, 0))
        self.stats.update(src_stats)

        mid = ctk.CTkFrame(r, fg_color="transparent")
        mid.grid(row=3, column=0, sticky="nsew", padx=16, pady=(12, 0))
        mid.grid_columnconfigure(0, weight=5, uniform="m")
        mid.grid_columnconfigure(1, weight=6, uniform="m")
        mid.grid_rowconfigure(0, weight=1)
        self.style_tree()
        self.users = self.table(mid, 0, "用户（点「积分模型」一列的单元格，下拉选择是否开通）",
                                [("name", "用户", 110, "w"), ("paid", "积分模型", 76, "center"), ("boards", "画板", 48, "center"),
                                 ("today", "今日", 48, "center"), ("total", "累计", 56, "center"), ("state", "状态", 80, "center")])
        self.user_ids: list[str] = []
        self.users.tag_configure("paid", foreground=OK)
        self.users.bind("<Button-1>", self.paid_menu)
        self.tasks = self.table(mid, 1, "正在运行的任务", [("user", "用户", 90, "w"), ("model", "模型", 150, "w"),
                                                        ("state", "状态", 90, "w"), ("time", "已用", 70, "center"),
                                                        ("prompt", "提示词", 200, "w")])

        box = ctk.CTkFrame(r, fg_color=CARD, corner_radius=10, border_width=1, border_color=EDGE)
        box.grid(row=4, column=0, sticky="nsew", padx=16, pady=(12, 16))
        box.grid_columnconfigure(0, weight=1)
        box.grid_rowconfigure(1, weight=1)
        head = ctk.CTkFrame(box, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 0))
        ctk.CTkLabel(head, text="日志", text_color=TEXT, font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        ctk.CTkSwitch(head, text="隐藏常规请求", variable=self.hide_noise, text_color=DIM, font=("Microsoft YaHei UI", 12),
                      progress_color=ACCENT).pack(side="right")
        self.log = ctk.CTkTextbox(box, fg_color="#1b1b1b", text_color=TEXT, font=("Consolas", 12), wrap="none", corner_radius=6)
        self.log.grid(row=1, column=0, sticky="nsew", padx=10, pady=10)
        t = self.log._textbox  # colour tags need the underlying tk widget
        t.tag_config("warn", foreground=WARN)
        t.tag_config("err", foreground=BAD)
        t.tag_config("dim", foreground=DIM)
        t.tag_config("ok", foreground=OK)
        self.log.configure(state="disabled")

    def style_tree(self) -> None:
        st = ttk.Style()
        st.theme_use("clam")
        st.configure("T.Treeview", background=CARD, fieldbackground=CARD, foreground=TEXT, borderwidth=0, rowheight=28,
                     font=("Microsoft YaHei UI", 10))
        st.configure("T.Treeview.Heading", background=EDGE, foreground=DIM, borderwidth=0, relief="flat",
                     font=("Microsoft YaHei UI", 10))
        st.map("T.Treeview", background=[("selected", "#3d4b66")], foreground=[("selected", TEXT)])
        st.map("T.Treeview.Heading", background=[("active", EDGE)])
        st.layout("T.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])

    def table(self, master, col: int, title: str, cols: list) -> ttk.Treeview:
        f = ctk.CTkFrame(master, fg_color=CARD, corner_radius=10, border_width=1, border_color=EDGE)
        f.grid(row=0, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0))
        f.grid_columnconfigure(0, weight=1)
        f.grid_rowconfigure(1, weight=1)
        ctk.CTkLabel(f, text=title, text_color=TEXT, font=("Microsoft YaHei UI", 13, "bold")).grid(row=0, column=0, sticky="w", padx=12, pady=(8, 4))
        tv = ttk.Treeview(f, style="T.Treeview", columns=[c[0] for c in cols], show="headings", selectmode="none")
        for key, text, w, anchor in cols:
            tv.heading(key, text=text, anchor=anchor)
            tv.column(key, width=w, anchor=anchor, stretch=key in ("name", "user", "prompt", "model"))
        tv.tag_configure("busy", foreground=ACCENT)
        tv.tag_configure("wait", foreground=WARN)
        sb = ctk.CTkScrollbar(f, command=tv.yview, fg_color=CARD)
        tv.configure(yscrollcommand=sb.set)
        tv.grid(row=1, column=0, sticky="nsew", padx=(8, 0), pady=(0, 8))
        sb.grid(row=1, column=1, sticky="ns", padx=(0, 4), pady=(0, 8))
        return tv

    # ---- actions
    def open_web(self) -> None:
        webbrowser.open(f"http://127.0.0.1:{self.settings.port}/")

    def clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    # ---- settings window: where each resolution comes from, sub-services, and the main config.json options
    ROUTES = {
        "原生出图": ("flow", ""),
        "SeedVR2（本地放大服务）": ("upscale", "seedvr2"),
        "关闭": ("off", ""),
    }
    NEED_RESTART = ("port", "user_concurrency", "gateway_url", "gateway_key")

    def open_settings(self) -> None:
        import json
        win = ctk.CTkToplevel(self.root, fg_color=BG)
        self.set_icon(win)
        win.title("服务器设置")
        win.geometry("740x680")
        win.transient(self.root)
        win.after(150, win.focus)
        cfg_path = ROOT / "config.json"
        raw = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
        up_raw = raw.get("upscale_service") or {}
        au_raw = raw.get("audio_service") or {}
        s = self.settings
        font = ("Microsoft YaHei UI", 13)

        def label(parent, text, color=TEXT, size=13):
            return ctk.CTkLabel(parent, text=text, text_color=color, font=("Microsoft YaHei UI", size))

        def entry(parent, value, width=300, show=None):
            e = ctk.CTkEntry(parent, width=width, show=show)
            e.insert(0, str(value))
            return e

        bar = ctk.CTkFrame(win, fg_color="transparent")
        bar.pack(side="bottom", fill="x", padx=16, pady=14)
        tabs = ctk.CTkTabview(win, fg_color=CARD, segmented_button_fg_color=EDGE, segmented_button_selected_color=ACCENT,
                              segmented_button_selected_hover_color=ACCENT, segmented_button_unselected_color=EDGE,
                              segmented_button_unselected_hover_color="#4a4a4a", text_color="#101418")
        tabs.pack(fill="both", expand=True, padx=16, pady=(14, 0))
        tg, ta, tf, tx = (tabs.add(n) for n in ("通用", "聚合API", "出图设置", "子服务"))
        f2: dict[str, ctk.CTkEntry] = {}

        def field(parent, row: int, text: str, key: str, val, width: int, show=None) -> None:
            label(parent, text).grid(row=row, column=0, sticky="w", padx=10, pady=7)
            f2[key] = entry(parent, val, width, show)
            f2[key].grid(row=row, column=1, columnspan=2, sticky="w", pady=7)

        def note(parent, row: int, text: str) -> None:
            label(parent, text, DIM, 12).grid(row=row, column=0, columnspan=3, sticky="w", padx=10, pady=(2, 8))

        for t in (tg, ta, tf):
            t.grid_columnconfigure(0, minsize=250)

        # --- 通用
        field(tg, 0, "端口（重启生效）", "port", s.port, 100)
        field(tg, 1, "上传图片上限（MB）", "max_upload_mb", round(s.max_upload_bytes / 1048576), 100)
        field(tg, 2, "每个用户同时生成的任务数上限（所有模型，重启生效）", "user_concurrency", s.user_concurrency, 100)
        note(tg, 3, "所有生成（Flow、ChatGPT、小云雀、LibTV、Lovart）都经聚合API；各个平台的开关、授权、Key 在聚合API的管理页里设置。")

        # --- 聚合API
        field(ta, 0, "聚合API 地址（terry2api，重启生效）", "gateway_url", s.gateway_url, 340)
        field(ta, 1, "聚合API Key（重启生效，没设置就留空）", "gateway_key", s.gateway_key, 340, "*")
        field(ta, 2, "生成任务超时（分钟）", "gateway_timeout", round(s.gateway_timeout / 60, 1), 100)
        note(ta, 3, "例如 http://192.168.100.123:8880 。画板里的模型、积分、可用来源都来自它；它那边停用或没授权的平台，这里不会出现。")

        # --- 出图设置：画布自己的出图处理（哪些模型出现由聚合API的来源设置决定）
        label(tf, "每个分辨率由谁来出：", TEXT).grid(row=0, column=0, columnspan=3, sticky="w", padx=10, pady=(8, 2))
        note(tf, 1, "选 SeedVR2（本地放大服务）时，先出较小的一档，再由「子服务」页配置的本地 SeedVR2 服务放大。关闭某个模型请在聚合API管理页「来源 → Flow → 设置」里填。")
        back = {v: k for k, v in self.ROUTES.items()}
        route_boxes: dict[str, ctk.CTkOptionMenu] = {}
        for i, size in enumerate(SIZE_ORDER):
            spec = s.resolutions.get(size, {})
            label(tf, size).grid(row=2 + i, column=0, sticky="w", padx=10, pady=5)
            kind = ("upscale", "seedvr2") if spec.get("route") in ("comfy", "upscale") else (spec.get("route", "flow"), "")
            box = ctk.CTkOptionMenu(tf, values=list(self.ROUTES), width=260, fg_color=EDGE, button_color=EDGE, font=font,
                                    dropdown_font=font)
            box.set(back.get(kind, "原生出图"))
            box.grid(row=2 + i, column=1, sticky="w", pady=5)
            route_boxes[size] = box

        # --- 子服务：图像放大子服务（SeedVR2）、语音生成子服务
        sub_scroll = ctk.CTkScrollableFrame(tx, fg_color="transparent")
        sub_scroll.pack(fill="both", expand=True)
        sub_scroll.grid_columnconfigure(0, minsize=185)
        sub_scroll.grid_columnconfigure(1, weight=1)

        def pick_file(ent: ctk.CTkEntry, title: str, patterns: list[tuple[str, str]]) -> None:
            init = Path(ent.get().strip()).parent if ent.get().strip() else ROOT
            p = filedialog.askopenfilename(parent=win, title=title, initialdir=str(init), filetypes=patterns)
            if p:
                ent.delete(0, "end")
                ent.insert(0, p)

        def pick_dir(ent: ctk.CTkEntry, title: str) -> None:
            init = Path(ent.get().strip()) if ent.get().strip() else ROOT
            p = filedialog.askdirectory(parent=win, title=title, initialdir=str(init))
            if p:
                ent.delete(0, "end")
                ent.insert(0, p)

        sr = 0
        # 1) 图像放大服务 (SeedVR2)
        up_s2 = dict(up_raw.get("seedvr2") or s.upscale_seedvr2 or {})
        label(sub_scroll, "图像放大服务（SeedVR2 · 独立子服务）", TEXT, 14).grid(row=sr, column=0, columnspan=3, sticky="w", padx=8, pady=(6, 2))
        sr += 1
        label(sub_scroll, "服务地址").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        up_url_e = entry(sub_scroll, s.upscale_url or up_raw.get("url") or "http://127.0.0.1:8876", 280)
        up_url_e.configure(placeholder_text="http://127.0.0.1:8876（留空 = 禁用独立放大）")
        up_url_e.grid(row=sr, column=1, sticky="w", pady=5)
        up_btns = ctk.CTkFrame(sub_scroll, fg_color="transparent")
        up_btns.grid(row=sr, column=2, sticky="w", padx=4)
        up_auto_var = tk.BooleanVar(value=bool(s.upscale_auto_start))
        up_status = label(sub_scroll, "", DIM, 12)

        def check_upscale(target: str) -> None:
            if not target:
                win.after(0, lambda: up_status.configure(text="未填写地址", text_color=DIM))
                return
            try:
                with httpx.Client(timeout=4, trust_env=False) as c:
                    r = c.get(target + "/health")
                    r.raise_for_status()
                    h = r.json()
                loaded = "已加载显存" if h.get("loaded") else "已就绪（未占显存）"
                vram = f" · 显存 {h.get('vram_allocated_mb', 0)} MB" if h.get("loaded") else ""
                miss = []
                if not h.get("unet_exists"):
                    miss.append("缺少扩散模型")
                if not h.get("vae_exists"):
                    miss.append("缺少VAE")
                msg = f"运行中 · {loaded}{vram}" + (f" · {' / '.join(miss)}" if miss else "")
                col = WARN if miss else OK
            except httpx.ConnectError:
                msg = "未启动（使用时自动拉起）" if up_auto_var.get() else "未启动"
                col = DIM
            except Exception as exc:
                msg, col = f"检测异常（{type(exc).__name__}）", WARN
            win.after(0, lambda: up_status.configure(text=msg, text_color=col))

        def test_upscale() -> None:
            up_status.configure(text="检测中…", text_color=DIM)
            threading.Thread(target=check_upscale, args=(up_url_e.get().strip().rstrip("/"),), daemon=True).start()

        def unload_upscale() -> None:
            target = up_url_e.get().strip().rstrip("/")
            if not target:
                return
            def work() -> None:
                try:
                    with httpx.Client(timeout=10, trust_env=False) as c:
                        c.post(target + "/v1/models/unload")
                    check_upscale(target)
                except Exception as exc:
                    win.after(0, lambda: up_status.configure(text=f"卸载失败：{type(exc).__name__}", text_color=BAD))
            threading.Thread(target=work, daemon=True).start()

        ctk.CTkButton(up_btns, text="测试连接", width=72, height=28, fg_color=EDGE, hover_color="#4a4a4a", command=test_upscale).pack(side="left", padx=(0, 6))
        ctk.CTkButton(up_btns, text="卸载显存", width=72, height=28, fg_color=EDGE, hover_color="#4a4a4a", command=unload_upscale).pack(side="left")
        sr += 1
        ctk.CTkCheckBox(sub_scroll, text="按需自动拉起并托管", variable=up_auto_var, font=font, text_color=TEXT).grid(row=sr, column=0, sticky="w", padx=8, pady=4)
        up_status.grid(row=sr, column=1, columnspan=2, sticky="w", pady=4)
        sr += 1

        label(sub_scroll, "空闲自动卸载（分钟）").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        up_idle_e = entry(sub_scroll, up_raw.get("idle_unload_minutes", round(s.upscale_idle_unload_minutes, 1)), 90)
        up_idle_e.grid(row=sr, column=1, sticky="w", pady=5)
        sr += 1

        label(sub_scroll, "SeedVR2 扩散模型").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        up_unet_e = entry(sub_scroll, up_s2.get("unet_path") or up_s2.get("unet") or r"C:\ComfyUI_Codex\ComfyUI\models\diffusion_models\seedvr2_7b_int8_convrot.safetensors", 360)
        up_unet_e.grid(row=sr, column=1, sticky="w", pady=5)
        ctk.CTkButton(sub_scroll, text="浏览", width=60, height=28, fg_color=EDGE, hover_color="#4a4a4a",
                      command=lambda: pick_file(up_unet_e, "选择 SeedVR2 扩散模型", [("Safetensors", "*.safetensors"), ("All", "*.*")])).grid(row=sr, column=2, sticky="w", padx=4)
        sr += 1

        label(sub_scroll, "SeedVR2 VAE").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        up_vae_e = entry(sub_scroll, up_s2.get("vae_path") or up_s2.get("vae") or r"C:\ComfyUI_Codex\ComfyUI\models\vae\seedvr2_ema_vae_fp16.safetensors", 360)
        up_vae_e.grid(row=sr, column=1, sticky="w", pady=5)
        ctk.CTkButton(sub_scroll, text="浏览", width=60, height=28, fg_color=EDGE, hover_color="#4a4a4a",
                      command=lambda: pick_file(up_vae_e, "选择 SeedVR2 VAE", [("Safetensors", "*.safetensors"), ("All", "*.*")])).grid(row=sr, column=2, sticky="w", padx=4)
        sr += 1

        label(sub_scroll, "颜色校正 / 分块大小").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        up_opt_f = ctk.CTkFrame(sub_scroll, fg_color="transparent")
        up_opt_f.grid(row=sr, column=1, columnspan=2, sticky="w", pady=5)
        up_cc_box = ctk.CTkComboBox(up_opt_f, width=130, values=["lab", "wavelet", "adain", "none"], state="readonly", font=font, dropdown_font=font)
        up_cc_box.set(str(up_s2.get("color_correction") or "lab"))
        up_cc_box.pack(side="left", padx=(0, 12))
        label(up_opt_f, "Tile:").pack(side="left", padx=(0, 6))
        up_tile_e = entry(up_opt_f, up_s2.get("tile", 512), 80)
        up_tile_e.pack(side="left")
        sr += 1

        # 2) 语音生成服务 (Audio)
        label(sub_scroll, "语音生成服务（TTS & 剪辑 · 独立子服务）", TEXT, 14).grid(row=sr, column=0, columnspan=3, sticky="w", padx=8, pady=(14, 2))
        sr += 1
        label(sub_scroll, "服务地址").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        au_url_e = entry(sub_scroll, s.audio_url or "http://127.0.0.1:8875", 280)
        au_url_e.grid(row=sr, column=1, sticky="w", pady=5)
        au_btns = ctk.CTkFrame(sub_scroll, fg_color="transparent")
        au_btns.grid(row=sr, column=2, sticky="w", padx=4)
        au_auto_var = tk.BooleanVar(value=bool(s.audio_auto_start))
        au_status = label(sub_scroll, "", DIM, 12)

        def check_audio(target: str) -> None:
            if not target:
                win.after(0, lambda: au_status.configure(text="未填写地址", text_color=DIM))
                return
            try:
                with httpx.Client(timeout=4, trust_env=False) as c:
                    r = c.get(target + "/health")
                    r.raise_for_status()
                    h = r.json()
                n_models = len(h.get("models_installed") or [])
                loaded_models = h.get("loaded_models") or []
                if loaded_models:
                    loaded = f"模型已加载（{', '.join(loaded_models)}）"
                elif h.get("engine_running"):
                    loaded = "引擎待机中（模型未加载）"
                else:
                    loaded = "已就绪（未占显存）"
                msg, col = f"运行中 · {loaded} · 本地模型 {n_models} 个", OK
            except httpx.ConnectError:
                msg = "未启动（使用时自动拉起）" if au_auto_var.get() else "未启动"
                col = DIM
            except Exception as exc:
                msg, col = f"检测异常（{type(exc).__name__}）", WARN
            win.after(0, lambda: au_status.configure(text=msg, text_color=col))

        def test_audio() -> None:
            au_status.configure(text="检测中…", text_color=DIM)
            threading.Thread(target=check_audio, args=(au_url_e.get().strip().rstrip("/"),), daemon=True).start()

        def unload_audio() -> None:
            target = au_url_e.get().strip().rstrip("/")
            if not target:
                return
            def work() -> None:
                try:
                    with httpx.Client(timeout=10, trust_env=False) as c:
                        c.post(target + "/v1/models/unload")
                    check_audio(target)
                except Exception as exc:
                    win.after(0, lambda: au_status.configure(text=f"卸载失败：{type(exc).__name__}", text_color=BAD))
            threading.Thread(target=work, daemon=True).start()

        ctk.CTkButton(au_btns, text="测试连接", width=72, height=28, fg_color=EDGE, hover_color="#4a4a4a", command=test_audio).pack(side="left", padx=(0, 6))
        ctk.CTkButton(au_btns, text="卸载显存", width=72, height=28, fg_color=EDGE, hover_color="#4a4a4a", command=unload_audio).pack(side="left")
        sr += 1
        ctk.CTkCheckBox(sub_scroll, text="按需自动拉起并托管", variable=au_auto_var, font=font, text_color=TEXT).grid(row=sr, column=0, sticky="w", padx=8, pady=4)
        au_status.grid(row=sr, column=1, columnspan=2, sticky="w", pady=4)
        sr += 1

        label(sub_scroll, "空闲自动卸载（分钟）").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        au_idle_e = entry(sub_scroll, au_raw.get("idle_unload_minutes", round(s.audio_idle_unload_minutes, 1)), 90)
        au_idle_e.grid(row=sr, column=1, sticky="w", pady=5)
        sr += 1

        label(sub_scroll, "语音模型目录").grid(row=sr, column=0, sticky="w", padx=8, pady=5)
        au_dir_e = entry(sub_scroll, au_raw.get("models_dir") or s.audio_models_dir or str(ROOT / "audio_service" / "models"), 360)
        au_dir_e.grid(row=sr, column=1, sticky="w", pady=5)
        ctk.CTkButton(sub_scroll, text="浏览", width=60, height=28, fg_color=EDGE, hover_color="#4a4a4a",
                      command=lambda: pick_dir(au_dir_e, "选择语音模型目录")).grid(row=sr, column=2, sticky="w", padx=4)
        sr += 1

        if up_url_e.get().strip():
            threading.Thread(target=check_upscale, args=(up_url_e.get().strip().rstrip("/"),), daemon=True).start()
        if au_url_e.get().strip():
            threading.Thread(target=check_audio, args=(au_url_e.get().strip().rstrip("/"),), daemon=True).start()

        def save() -> None:
            res: dict = {}
            for size, box in route_boxes.items():
                kind, eng = self.ROUTES[box.get()]
                res[size] = {"route": kind, **({"engine": eng} if eng else {})}
            try:
                vals = {
                    "port": int(f2["port"].get()),
                    "user_concurrency": max(1, min(64, int(f2["user_concurrency"].get()))),
                    "max_upload_bytes": max(1, int(float(f2["max_upload_mb"].get()))) * 1048576,
                    "gateway_timeout": max(60.0, float(f2["gateway_timeout"].get()) * 60),
                    "up_idle_min": max(0.5, float(up_idle_e.get())),
                    "up_tile": max(128, int(up_tile_e.get())),
                    "au_idle_min": max(0.5, float(au_idle_e.get())),
                }
            except ValueError:
                messagebox.showerror("设置", "端口、并发张数、超时、分块大小、卸载分钟数和上传上限都需要是数字", parent=win)
                return
            before = {k: getattr(self.settings, k) for k in self.NEED_RESTART}
            old_keys = ("flow_base_url", "flow_api_key", "max_parallel_jobs", "gpt_base_url", "gpt_api_key", "apis", "use_gateway",
                        "cloud_base_url", "cloud_api_key", "cloud_timeout")
            if any(k in raw for k in old_keys):   # the direct Flow / ChatGPT settings are gone: keep a copy once, then drop them
                bak = cfg_path.with_name("config.json.before-gateway")
                if not bak.exists():
                    bak.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                for k in old_keys:
                    raw.pop(k, None)
            raw.pop("job_timeout", None)   # no longer used: gateway_timeout is the longest a generation may run
            raw.update(port=vals["port"], user_concurrency=vals["user_concurrency"],
                       max_upload_bytes=vals["max_upload_bytes"], gateway_timeout=vals["gateway_timeout"],
                       gateway_url=f2["gateway_url"].get().strip().rstrip("/"), gateway_key=f2["gateway_key"].get().strip())
            raw.pop("disabled_models", None)   # moved: switched off per source in the aggregation API

            up_url_val = up_url_e.get().strip().rstrip("/")
            au_url_val = au_url_e.get().strip().rstrip("/")
            raw["upscale_service"] = {
                **up_raw,
                "url": up_url_val,
                "auto_start": bool(up_auto_var.get()),
                "idle_unload_minutes": vals["up_idle_min"],
                "timeout": up_raw.get("timeout", 1800),
                "seedvr2": {
                    **up_s2,
                    "unet_path": up_unet_e.get().strip(),
                    "vae_path": up_vae_e.get().strip(),
                    "color_correction": up_cc_box.get().strip() or "lab",
                    "tile": vals["up_tile"],
                    "steps": int(up_s2.get("steps") or 1),
                },
            }
            raw["audio_service"] = {
                **au_raw,
                "url": au_url_val,
                "auto_start": bool(au_auto_var.get()),
                "idle_unload_minutes": vals["au_idle_min"],
                "models_dir": au_dir_e.get().strip(),
            }
            raw.pop("comfyui", None)
            raw["resolutions"] = res
            raw.pop("max_count", None)
            raw.pop("disabled_sizes", None)     # superseded by the "关闭" choice
            cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            new = load_settings()
            for f in dataclasses.fields(Settings):
                if f.name not in ("host", "port", "data_dir"):
                    setattr(self.settings, f.name, getattr(new, f.name))

            def notify_subservices() -> None:
                for target in (up_url_val, au_url_val):
                    if not target:
                        continue
                    try:
                        with httpx.Client(timeout=4, trust_env=False) as c:
                            c.post(target + "/v1/config/reload")
                    except Exception:
                        pass

            threading.Thread(target=notify_subservices, daemon=True).start()
            logging.getLogger("uvicorn.error").info("服务器设置已保存")
            win.destroy()
            if any(before[k] != getattr(new, k) for k in self.NEED_RESTART):
                if messagebox.askyesno("设置", "有几项要重启服务才会生效，现在重启吗？"):
                    self.restart(confirm=False)

        ctk.CTkButton(bar, text="保存", width=90, fg_color=ACCENT, text_color="#101418", hover_color="#9bbcff", command=save).pack(side="right")
        ctk.CTkButton(bar, text="取消", width=90, fg_color=CARD, hover_color=EDGE, border_width=1, border_color=EDGE, text_color=TEXT,
                      command=win.destroy).pack(side="right", padx=8)

    def clean_assets(self) -> None:
        dlg = ctk.CTkInputDialog(text="清理回收站中多少天前、没有被任何画板、头像或进行中任务使用的素材？\n（单位：天，最短 1 天）", title="清理回收站")
        raw = (dlg.get_input() or "").strip()
        if not raw:
            return
        try:
            days = max(1.0, float(raw))
        except ValueError:
            messagebox.showerror("清理回收站", "请输入数字（天数）")
            return
        res = cleanup.scan(self.settings, days)
        mb = res.bytes / 1048576
        if not res.ids:
            messagebox.showinfo("清理回收站", f"回收站中没有可清理的素材。\n素材共 {res.total_files} 个，其中 {res.kept_young} 个未被使用但不足 {days:g} 天。")
            return
        if not messagebox.askyesno("清理回收站", f"找到 {len(res.ids)} 个未使用的素材（共 {mb:.1f} MB），都已超过 {days:g} 天。\n"
                                          f"删除后无法恢复，确定删除吗？"):
            return
        n, freed = cleanup.delete(self.settings, res.ids)
        logging.getLogger("uvicorn.error").info("清理回收站：删除 %d 个素材，释放 %.1f MB", n, freed / 1048576)
        messagebox.showinfo("清理回收站", f"已删除 {n} 个，释放 {freed / 1048576:.1f} MB。")

    def restart(self, confirm: bool = True) -> None:
        if confirm and not messagebox.askyesno("重启服务", "重启会中断正在进行的请求，确定吗？"):
            return
        logging.getLogger("uvicorn.error").info("—— 重启服务 ——")
        self.root.config(cursor="watch")

        def work() -> None:
            self.server.stop()
            try:
                _reload_backend()
            except Exception as exc:
                logging.getLogger("uvicorn.error").error("重新加载后端模块失败：%s", exc)
            self.settings = load_settings()
            self.server = ServerThread(self.settings)
            self.server.start()
            self.root.after(0, lambda: self.root.config(cursor=""))

        threading.Thread(target=work, daemon=True).start()

    def close(self) -> None:
        if not messagebox.askyesno("退出", "退出控制台会同时停止服务，局域网里的用户将无法使用。确定退出吗？"):
            return
        self.server.stop(8)
        self.root.destroy()

    # ---- data
    def cloud_loop(self) -> None:
        """Poll the terry2api aggregation service (小云雀 / LibTV / Lovart): up or down, which platforms are set up,
        and whether its browser extension is connected."""
        fails = 0
        while True:
            s = self.settings
            if not s.gateway_url:
                self.cloud = {"health": None, "ext": None, "error": "", "off": True, "balances": [], "tasks": []}
                time.sleep(10)
                continue
            try:
                headers = {"Authorization": f"Bearer {s.gateway_key}"} if s.gateway_key else {}
                with httpx.Client(timeout=10, trust_env=False) as c:
                    h = c.get(s.gateway_url + "/health")
                    h.raise_for_status()
                    try:
                        e = c.get(s.gateway_url + "/v1/extension", headers=headers)
                        ext = e.json() if e.status_code == 200 else None
                    except Exception:
                        ext = None
                    try:
                        t = c.get(s.gateway_url + "/v1/tasks", params={"limit": 100}, headers=headers)
                        tasks = t.json().get("tasks", []) if t.status_code == 200 else self.cloud.get("tasks", [])
                    except Exception:
                        tasks = self.cloud.get("tasks", [])
                    self.cloud = {**self.cloud, "health": h.json(), "ext": ext, "error": "", "tasks": tasks, "off": False}
                fails = 0
            except Exception as exc:
                fails += 1
                if fails >= 2 or self.cloud.get("health") is None:
                    self.cloud = {**self.cloud, "health": None, "ext": None, "error": type(exc).__name__, "off": False}
            time.sleep(3 if fails else 10)

    def cloud_credit_loop(self) -> None:
        """Credits of the three platforms. Asking terry2api can take a while (it may go through the browser extension),
        so this has its own slow loop instead of holding up the status poll."""
        while True:
            s = self.settings
            if s.gateway_url and self.cloud.get("health") is not None:
                try:
                    headers = {"Authorization": f"Bearer {s.gateway_key}"} if s.gateway_key else {}
                    with httpx.Client(timeout=60, trust_env=False) as c:
                        r = c.get(s.gateway_url + "/v1/balances", headers=headers)
                        r.raise_for_status()
                        self.cloud["balances"] = r.json().get("items", [])
                except Exception:
                    pass   # keep the last reading
                time.sleep(60)
            else:
                time.sleep(5)

    def paid_menu(self, event) -> None:
        """Click a user's 「积分模型」 cell: a drop-down with 未开通 / 已开通. Everyone else only gets the free models."""
        if self.users.identify_region(event.x, event.y) != "cell" or self.users.identify_column(event.x) != "#2":
            return
        row = self.users.identify_row(event.y)
        if not row:
            return
        idx = self.users.index(row)
        if idx >= len(self.user_ids):
            return
        uid, name = self.user_ids[idx], self.users.set(row, "name")
        now = self.users.set(row, "paid").startswith("已开通")
        menu = tk.Menu(self.root, tearoff=0, bg=CARD, fg=TEXT, activebackground=EDGE, activeforeground=TEXT, bd=0, font=("Microsoft YaHei UI", 10))
        for label, on in (("未开通（只能用免费模型）", False), ("已开通（可用积分模型）", True)):
            menu.add_command(label=("✓ " if on == now else "    ") + label, command=lambda on=on: self.set_paid(uid, name, on, now))
        x, y, _w, h = self.users.bbox(row, "#2")
        menu.tk_popup(self.users.winfo_rootx() + x, self.users.winfo_rooty() + y + h)

    def set_paid(self, uid: str, name: str, on: bool, now: bool) -> None:
        if on == now:
            return
        if on and not messagebox.askyesno("开通积分模型", f"给「{name}」开通积分模型？" + chr(10) + "开通后他可以使用会消耗聚合API积分的模型（小云雀 / LibTV / Lovart 的付费档位和视频）。"):
            return
        try:
            db = sqlite3.connect(self.settings.db_path.as_posix(), timeout=5)
            try:
                db.execute("UPDATE users SET paid=? WHERE id=?", (1 if on else 0, uid))
                db.commit()
            finally:
                db.close()
        except sqlite3.Error as exc:
            messagebox.showerror("没有保存", f"写数据库失败：{exc}")

    def query(self) -> tuple[list, list]:
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        db = sqlite3.connect(f"file:{self.settings.db_path.as_posix()}?mode=ro", uri=True, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            users = db.execute(
                "SELECT u.id, u.name, u.paid, "
                " (SELECT COUNT(*) FROM boards b WHERE b.user=u.id) AS boards,"
                " (SELECT COUNT(*) FROM jobs j WHERE j.user=u.id AND (j.status='done' OR j.extra LIKE '%\"flow_done\"%') AND j.finished>=?) AS today,"
                " (SELECT COUNT(*) FROM jobs j WHERE j.user=u.id AND (j.status='done' OR j.extra LIKE '%\"flow_done\"%')) AS total,"
                " (SELECT COUNT(*) FROM jobs j WHERE j.user=u.id AND j.status='running') AS running,"
                " (SELECT COUNT(*) FROM jobs j WHERE j.user=u.id AND j.status='queued') AS queued "
                "FROM users u ORDER BY running DESC, queued DESC, today DESC, u.name", (midnight,)).fetchall()
            tasks = db.execute(
                "SELECT COALESCE(u.name,'?') AS user, j.model, j.status, j.progress, j.created, j.started, j.prompt "
                "FROM jobs j LEFT JOIN users u ON u.id=j.user WHERE j.status IN ('queued','running') ORDER BY j.created").fetchall()
            return users, tasks
        finally:
            db.close()

    def refresh(self) -> None:
        try:
            users, tasks = self.query()
        except Exception:
            users, tasks = [], []
        run = sum(1 for t in tasks if t["status"] == "running")
        wait = len(tasks) - run
        srv = self.server
        if srv.running:
            self.stats["server"].set("运行中", f"端口 {self.settings.port} · 已运行 {fmt_duration(time.time() - srv.started)}", OK)
        elif srv.error:
            self.stats["server"].set("启动失败", srv.error[:40], BAD)
        else:
            self.stats["server"].set("启动中…", f"端口 {self.settings.port}", WARN)

        cl = self.cloud
        if cl.get("off"):
            self.stats["cloud"].set("未配置", "设置里填聚合API地址", DIM)
            for k in ("ctasks", *(k for k, _ in SOURCE_TILES)):
                self.stats[k].set("–", "", DIM)
        elif cl["health"] is not None:
            provs = cl["health"].get("providers") or {}
            ext = cl.get("ext") or {}
            on = [k for k, _ in SOURCE_TILES if provs.get(k)]
            sub = f"来源 {len(on)}/{len(SOURCE_TILES)} 可用 · 扩展{'已连接' if ext.get('connected') else '未连接'}"
            self.stats["cloud"].set("正常" if on else "无可用来源", sub, OK if on and ext.get("connected") else WARN)
            bal = {b.get("provider"): b for b in cl.get("balances") or []}
            for k, _ in SOURCE_TILES:
                b = bal.get(k)
                if not provs.get(k):
                    self.stats[k].set("未启用", "聚合API里停用或没配置", DIM)
                elif b and b.get("ok") and str(b.get("balance")) not in ("?", "—", "None", ""):
                    try:
                        val = f"{float(b['balance']):,.0f}"
                    except (TypeError, ValueError):
                        val = str(b["balance"])
                    parts = []
                    if k == "flow" and b.get("image_daily"):
                        # Flow: today's image quota is what matters; the account credits are secondary
                        daily = b["image_daily"]
                        main = next((d for d in daily if d.get("key") != "pro"), daily[0])
                        val = f"{main.get('used')}/{main.get('limit')}"
                        sub = ["今日出图"] + [f"Pro {d.get('used')}/{d.get('limit')}" for d in daily if d is not main] + [f"剩余点数 {b['balance']}"]
                        self_stat = self.stats[k]
                        self_stat.set(val, " · ".join(sub))
                        continue
                    if b.get("unlimited"):
                        parts.append(f"无限低速 {len(b['unlimited'])} 个")
                    if b.get("expire"):
                        parts.append(f"到期 {b['expire']}")
                    self.stats[k].set(val, " · ".join(parts) or "剩余积分")
                elif b and b.get("error"):
                    self.stats[k].set("未读到", str(b["error"])[:34], WARN)
                else:
                    self.stats[k].set("可用", "", OK)
            ctasks = cl.get("tasks") or []
            crun = sum(1 for t in ctasks if t.get("status") == "running")
            cwait = sum(1 for t in ctasks if t.get("status") == "queued")
            midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            done = sum(1 for t in ctasks if t.get("status") == "done" and (t.get("finished") or 0) >= midnight)
            self.stats["ctasks"].set(str(done), f"聚合API 里运行 {crun} · 排队 {cwait}", ACCENT if crun + cwait else TEXT)
        elif cl["error"]:
            self.stats["cloud"].set("无法连接", f"{cl['error']} · 聚合API没有启动？", BAD)
            for k in ("ctasks", *(k for k, _ in SOURCE_TILES)):
                self.stats[k].set("–", "", DIM)
        self.stats["jobs"].set(str(len(tasks)), f"运行 {run} · 排队 {wait}", ACCENT if tasks else TEXT)

        self.user_ids = [r["id"] for r in users]
        self.fill(self.users, [((r["name"], "已开通 ▾" if r["paid"] else "未开通 ▾", r["boards"], r["today"], r["total"],
                                 f"生成中 {r['running']}" if r["running"] else f"排队 {r['queued']}" if r["queued"] else "空闲"),
                                (("busy",) if r["running"] else ("wait",) if r["queued"] else ()) + (("paid",) if r["paid"] else ())) for r in users])
        now = time.time()
        self.fill(self.tasks, [((t["user"], t["model"], "生成中" if t["status"] == "running" else "排队中",
                                 fmt_duration(now - (t["started"] or t["created"])), (t["prompt"] or "").replace("\n", " ")[:80]),
                                ("busy",) if t["status"] == "running" else ("wait",)) for t in tasks])
        self.root.after(2000, self.refresh)

    @staticmethod
    def fill(tv: ttk.Treeview, rows: list) -> None:
        tv.delete(*tv.get_children())
        for values, tags in rows:
            tv.insert("", "end", values=values, tags=tags)

    def pump_log(self) -> None:
        lines: list[tuple[int, str]] = []
        try:
            while len(lines) < 400:
                lines.append(self.logq.get_nowait())
        except queue.Empty:
            pass
        if lines:
            t = self.log._textbox
            at_bottom = t.yview()[1] > 0.98
            t.configure(state="normal")
            for level, text in lines:
                if self.hide_noise.get() and NOISE.search(text):
                    continue
                tag = "err" if level >= logging.ERROR or re.search(r'" (4\d\d|5\d\d) ', text) else "warn" if level >= logging.WARNING else ""
                t.insert("end", text + "\n", tag)
            extra = int(t.index("end-1c").split(".")[0]) - LOG_LIMIT
            if extra > 0:
                t.delete("1.0", f"{extra + 1}.0")
            t.configure(state="disabled")
            if at_bottom:
                t.see("end")
        self.root.after(150, self.pump_log)

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    Console().run()


if __name__ == "__main__":
    main()
