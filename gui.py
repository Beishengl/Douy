#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
抖音作品与评论采集器 — 桌面图形界面 (Tkinter)
双击运行或打包为 EXE 后可直接使用，无需记忆命令行参数。
"""

import asyncio
import http.server
import os
import queue
import shutil
import sys
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
import webbrowser

# PyInstaller --windowed 模式下 stdout/stderr 可能为 None，且工作目录需切到程序所在目录
if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    BUNDLE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    BUNDLE_DIR = APP_DIR

os.chdir(APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

# 禁用 tqdm 终端进度条刷新，避免界面日志区刷屏或无控制台时出错
os.environ.setdefault("TQDM_DISABLE", "1")


def _ensure_default_config():
    """若当前目录缺少 config.yaml，从打包资源复制或生成默认配置。"""
    target = os.path.join(APP_DIR, "config.yaml")
    if os.path.exists(target):
        return
    bundled = os.path.join(BUNDLE_DIR, "config.yaml")
    if os.path.exists(bundled) and os.path.abspath(bundled) != os.path.abspath(target):
        shutil.copy2(bundled, target)
        return
    default_yaml = (
        "data_dir: data\n"
        "users: []\n"
        "sqlite: true\n"
        "crawler:\n"
        "  request_delay: 1\n"
        "  download_threads: 6\n"
        "log:\n"
        "  console_level: INFO\n"
        "  file_level: DEBUG\n"
    )
    with open(target, "w", encoding="utf-8") as f:
        f.write(default_yaml)


def _ensure_docs_assets():
    """确保工作目录下 docs/ 存在展示页静态资源（index.html / css / js / emoji.json）。"""
    docs_dir = os.path.join(APP_DIR, "docs")
    os.makedirs(docs_dir, exist_ok=True)
    bundled_docs = os.path.join(BUNDLE_DIR, "docs")
    if not os.path.exists(bundled_docs):
        return
    for name in ("index.html", "comment.css", "comment.js", "emoji.json"):
        src = os.path.join(bundled_docs, name)
        dst = os.path.join(docs_dir, name)
        if os.path.exists(src) and not os.path.exists(dst):
            shutil.copy2(src, dst)


class _QueueStream:
    """将 stdout/stderr 输出转发到线程安全队列，供 Tkinter 主线程读取。"""

    def __init__(self, msg_queue: queue.Queue):
        self._queue = msg_queue
        self.encoding = "utf-8"

    def write(self, text: str):
        if text:
            self._queue.put(("log", text))

    def flush(self):
        pass

    def isatty(self) -> bool:
        return False


class _DocsHandler(http.server.SimpleHTTPRequestHandler):
    """本地展示页静态服务器：/upload/ 映射到工作目录 upload/，其余映射到 docs/。"""

    def translate_path(self, path: str) -> str:
        clean = path.split("?", 1)[0].split("#", 1)[0]
        self.directory = APP_DIR if clean.startswith("/upload/") else os.path.join(APP_DIR, "docs")
        return super().translate_path(path)

    def log_message(self, format, *args):
        pass


_LOG_QUEUE: queue.Queue = queue.Queue()
_QUEUE_STREAM = _QueueStream(_LOG_QUEUE)
sys.stdout = _QUEUE_STREAM
sys.stderr = _QUEUE_STREAM

_ensure_default_config()
_ensure_docs_assets()

from core.api import CookieExpiredError, DouyinAPI
from core.database import SQLiteDatabase
from main import cleanup, run_all, run_single_video, TaskRunner
from scripts.build_comment import SiteBuilder
from utils.field_config import UserManager


SINGLE_MODE_MAP = {
    "全量采集（作品 + 评论 + 回复）": "all",
    "仅采集一级评论": "comment",
    "仅采集二级回复": "reply",
    "仅采集作品信息": "video",
}

USER_MODE_MAP = {
    "全量采集（作品 → 评论 → 回复）": "all",
    "仅采集作品": "video",
    "仅采集评论": "comment",
    "仅采集回复": "reply",
}


class DouyinGuiApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("抖音作品与评论采集器")
        self.root.geometry("840x660")
        self.root.minsize(740, 560)

        self._running = False
        self._worker_thread = None
        self._web_server = None
        self._web_port = None

        self._build_ui()
        self._refresh_cookie_status()
        self._refresh_user_choices()
        self._poll_queue()

    # ==================== 界面构建 ====================

    def _build_ui(self):
        main_frame = ttk.Frame(self.root, padding=12)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. Cookie 状态栏与快捷功能
        cookie_frame = ttk.LabelFrame(main_frame, text="1. 登录状态与快捷操作", padding=8)
        cookie_frame.pack(fill=tk.X, pady=(0, 8))

        self.cookie_status_var = tk.StringVar(value="检测中...")
        ttk.Label(cookie_frame, textvariable=self.cookie_status_var).pack(side=tk.LEFT, padx=(4, 12))

        ttk.Button(cookie_frame, text="打开数据目录", command=self._open_data_dir).pack(side=tk.RIGHT, padx=4)
        ttk.Button(cookie_frame, text="打开展示网页", command=self._build_and_open_site_async).pack(side=tk.RIGHT, padx=4)
        ttk.Button(cookie_frame, text="验证 Cookie", command=self._verify_cookie_async).pack(side=tk.RIGHT, padx=4)
        ttk.Button(cookie_frame, text="设置 / 更新 Cookie", command=self._open_cookie_dialog).pack(side=tk.RIGHT, padx=4)

        # 2. 采集方式选项卡
        self.notebook = ttk.Notebook(main_frame)
        self.notebook.pack(fill=tk.X, pady=(0, 8))

        # Tab 1: 单条视频采集
        single_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(single_tab, text=" 单条视频采集（推荐） ")

        ttk.Label(single_tab, text="视频链接 / 分享文案 / 视频 ID:").grid(row=0, column=0, sticky=tk.W, pady=(0, 6))

        url_row = ttk.Frame(single_tab)
        url_row.grid(row=1, column=0, columnspan=3, sticky=tk.EW, pady=(0, 8))
        single_tab.columnconfigure(0, weight=1)

        self.single_url_var = tk.StringVar()
        self.single_url_entry = ttk.Entry(url_row, textvariable=self.single_url_var)
        self.single_url_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(url_row, text="粘贴", width=7, command=self._paste_url).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(url_row, text="清空", width=7, command=lambda: self.single_url_var.set("")).pack(side=tk.LEFT)

        opt_row = ttk.Frame(single_tab)
        opt_row.grid(row=2, column=0, columnspan=3, sticky=tk.W)

        ttk.Label(opt_row, text="采集范围:").pack(side=tk.LEFT, padx=(0, 6))
        self.single_mode_var = tk.StringVar(value="全量采集（作品 + 评论 + 回复）")
        single_combo = ttk.Combobox(
            opt_row,
            textvariable=self.single_mode_var,
            values=list(SINGLE_MODE_MAP.keys()),
            state="readonly",
            width=28,
        )
        single_combo.pack(side=tk.LEFT, padx=(0, 16))

        self.single_skip_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt_row, text="跳过已采集的数据", variable=self.single_skip_var).pack(side=tk.LEFT, padx=(0, 12))

        self.single_download_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(opt_row, text="仅下载媒体（不采新数据）", variable=self.single_download_var).pack(side=tk.LEFT)

        # Tab 2: 博主批量采集
        user_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(user_tab, text=" 博主批量采集 ")
        user_tab.columnconfigure(1, weight=1)

        ttk.Label(user_tab, text="选择目标博主:").grid(row=0, column=0, sticky=tk.W, pady=(0, 8), padx=(0, 8))
        user_select_row = ttk.Frame(user_tab)
        user_select_row.grid(row=0, column=1, sticky=tk.EW, pady=(0, 8))

        self.user_choice_var = tk.StringVar()
        self.user_combo = ttk.Combobox(user_select_row, textvariable=self.user_choice_var, state="readonly")
        self.user_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(user_select_row, text="刷新列表", command=self._refresh_user_choices).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(user_select_row, text="编辑 config.yaml", command=self._open_config_file).pack(side=tk.LEFT)

        ttk.Label(user_tab, text="或指定 sec_uid:").grid(row=1, column=0, sticky=tk.W, pady=(0, 8), padx=(0, 8))
        self.custom_sec_uid_var = tk.StringVar()
        ttk.Entry(user_tab, textvariable=self.custom_sec_uid_var).grid(row=1, column=1, sticky=tk.EW, pady=(0, 8))

        user_opt_row = ttk.Frame(user_tab)
        user_opt_row.grid(row=2, column=0, columnspan=2, sticky=tk.W)

        ttk.Label(user_opt_row, text="采集类型:").pack(side=tk.LEFT, padx=(0, 6))
        self.user_mode_var = tk.StringVar(value="全量采集（作品 → 评论 → 回复）")
        ttk.Combobox(
            user_opt_row,
            textvariable=self.user_mode_var,
            values=list(USER_MODE_MAP.keys()),
            state="readonly",
            width=26,
        ).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Label(user_opt_row, text="限制视频数(0不限):").pack(side=tk.LEFT, padx=(0, 4))
        self.user_limit_var = tk.StringVar(value="0")
        ttk.Entry(user_opt_row, textvariable=self.user_limit_var, width=6).pack(side=tk.LEFT, padx=(0, 12))

        self.user_skip_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(user_opt_row, text="跳过已采", variable=self.user_skip_var).pack(side=tk.LEFT, padx=(0, 8))

        self.user_download_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(user_opt_row, text="仅下载媒体", variable=self.user_download_var).pack(side=tk.LEFT)

        # 3. 执行按钮栏
        action_frame = ttk.Frame(main_frame)
        action_frame.pack(fill=tk.X, pady=(0, 8))

        self.start_btn = ttk.Button(action_frame, text="▶ 开始采集", command=self._on_start)
        self.start_btn.pack(side=tk.LEFT, padx=(0, 8))

        self.auto_site_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(action_frame, text="采集完成后自动生成展示网页", variable=self.auto_site_var).pack(side=tk.LEFT, padx=(0, 12))

        ttk.Button(action_frame, text="清空日志", command=self._clear_log).pack(side=tk.LEFT)

        self.run_state_var = tk.StringVar(value="就绪")
        ttk.Label(action_frame, textvariable=self.run_state_var).pack(side=tk.RIGHT)

        # 4. 实时日志区
        log_frame = ttk.LabelFrame(main_frame, text="运行日志", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        self.log_text = scrolledtext.ScrolledText(
            log_frame,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 9),
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    # ==================== 辅助交互 ====================

    def _paste_url(self):
        try:
            text = self.root.clipboard_get()
            self.single_url_var.set(text.strip())
        except tk.TclError:
            pass

    def _clear_log(self):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _append_log(self, text: str):
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, text)
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _poll_queue(self):
        while True:
            try:
                kind, payload = _LOG_QUEUE.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                self._append_log(payload)
            elif kind == "cookie_status":
                self.cookie_status_var.set(payload)
            elif kind == "open_url":
                webbrowser.open(payload)
            elif kind == "done":
                ok, msg = payload
                self._set_running(False, "完成" if ok else "出错")
                if ok:
                    messagebox.showinfo("完成", msg)
                else:
                    messagebox.showerror("出错", msg)
        self.root.after(100, self._poll_queue)

    def _set_running(self, running: bool, status_text: str):
        self._running = running
        self.run_state_var.set(status_text)
        self.start_btn.configure(state=tk.DISABLED if running else tk.NORMAL)

    def _refresh_cookie_status(self):
        cookie_path = os.path.join(APP_DIR, "cookie.txt")
        if os.path.exists(cookie_path) and os.path.getsize(cookie_path) > 0:
            self.cookie_status_var.set("已配置 cookie.txt（可点击「验证 Cookie」）")
        else:
            self.cookie_status_var.set("未配置 cookie.txt（请先设置）")

    def _refresh_user_choices(self):
        UserManager().reload_config()
        users = UserManager().get_active_users()
        self._users_cache = users
        choices = [f"全部启用用户（共 {len(users)} 个）"]
        for u in users:
            name = u.get("nickname") or "未命名"
            choices.append(f"{name} | {u['sec_uid']}")
        self.user_combo["values"] = choices
        self.user_choice_var.set(choices[0])

    def _open_data_dir(self):
        data_dir = UserManager().get_data_dir()
        os.makedirs(data_dir, exist_ok=True)
        os.startfile(data_dir)

    def _open_config_file(self):
        cfg = os.path.join(APP_DIR, "config.yaml")
        if os.path.exists(cfg):
            os.startfile(cfg)

    def _build_site_data(self) -> bool:
        """根据本地已采集数据生成 docs/data/comment/ 展示页数据。"""
        _ensure_docs_assets()
        um = UserManager()
        um.reload_config()
        data_dir = um.get_data_dir()
        docs_dir = os.path.join(APP_DIR, "docs")
        if not os.path.exists(data_dir):
            print("[展示网页] 暂无采集数据目录，请先采集视频或评论数据。")
            return False

        use_sqlite = bool(um._config.get("sqlite", True))
        print("\n[展示网页] 正在生成网页展示数据...")
        builder = SiteBuilder(
            data_dir=data_dir,
            output_dir=docs_dir,
            upload_dir="upload",
            use_sqlite=use_sqlite,
        )
        builder.build()
        index_json = os.path.join(docs_dir, "data", "comment", "index.json")
        if os.path.exists(index_json):
            print(f"[展示网页] 生成完成 → {docs_dir}")
            return True
        print("[展示网页] 未找到可用的已采集作品/评论数据，无法生成展示页。")
        return False

    def _ensure_web_server(self) -> str:
        """启动内置本地静态网页服务器并返回访问 URL。"""
        if self._web_server is None:
            self._web_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DocsHandler)
            self._web_port = self._web_server.server_address[1]
            threading.Thread(target=self._web_server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._web_port}/"

    def _build_and_open_site_async(self):
        if self._running:
            messagebox.showinfo("提示", "正在采集中，请等待采集完成后再打开展示网页。")
            return

        def worker():
            try:
                ok = self._build_site_data()
                if ok:
                    url = self._ensure_web_server()
                    print(f"[展示网页] 已启动本地服务：{url}")
                    _LOG_QUEUE.put(("open_url", url))
                else:
                    _LOG_QUEUE.put(("done", (False, "暂无已采集的视频数据，请先执行一次采集后再打开展示网页。")))
            except Exception as e:
                import traceback
                _LOG_QUEUE.put(("log", traceback.format_exc()))
                _LOG_QUEUE.put(("done", (False, f"生成展示网页失败：{e}")))

        threading.Thread(target=worker, daemon=True).start()

    def _open_cookie_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("设置 / 更新 cookie.txt")
        dlg.geometry("560x300")
        dlg.transient(self.root)
        dlg.grab_set()

        frame = ttk.Frame(dlg, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="请从浏览器（F12 → 网络/Application → Cookies → douyin.com）复制完整 Cookie 粘贴到下方：",
        ).pack(anchor=tk.W, pady=(0, 6))

        txt = scrolledtext.ScrolledText(frame, wrap=tk.WORD, height=9, font=("Consolas", 9))
        txt.pack(fill=tk.BOTH, expand=True, pady=(0, 10))

        cookie_path = os.path.join(APP_DIR, "cookie.txt")
        if os.path.exists(cookie_path):
            try:
                with open(cookie_path, "r", encoding="utf-8") as f:
                    txt.insert("1.0", f.read().strip())
            except Exception:
                pass

        def save():
            val = txt.get("1.0", tk.END).strip()
            if not val:
                messagebox.showwarning("提示", "Cookie 不能为空", parent=dlg)
                return
            with open(cookie_path, "w", encoding="utf-8") as f:
                f.write(val)
            UserManager().reload_config()
            if DouyinAPI._instance is not None:
                DouyinAPI._instance._verified = False
                DouyinAPI._instance._cookie_dict = {}
            self._refresh_cookie_status()
            dlg.destroy()
            self._verify_cookie_async()

        btn_row = ttk.Frame(frame)
        btn_row.pack(fill=tk.X)
        ttk.Button(btn_row, text="保存并验证", command=save).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btn_row, text="取消", command=dlg.destroy).pack(side=tk.RIGHT)

    def _verify_cookie_async(self):
        if self._running:
            return
        UserManager().reload_config()
        cookie = UserManager().get_cookie()
        if not cookie:
            messagebox.showwarning("提示", "cookie.txt 为空，请先设置 Cookie")
            return

        def worker():
            try:
                async def _check():
                    api = DouyinAPI(cookie)
                    api._verified = False
                    await api.verify_cookie()
                    await api.close()

                asyncio.run(_check())
                _LOG_QUEUE.put(("cookie_status", "✓ Cookie 验证通过（已登录）"))
            except Exception as e:
                _LOG_QUEUE.put(("cookie_status", f"✗ Cookie 无效：{e}"))
            finally:
                DouyinAPI._instance = None

        threading.Thread(target=worker, daemon=True).start()

    # ==================== 执行采集 ====================

    def _on_start(self):
        if self._running:
            return

        UserManager().reload_config()
        if not UserManager().get_cookie():
            messagebox.showwarning("缺少 Cookie", "请先点击「设置 / 更新 Cookie」配置登录 Cookie。")
            return

        tab_idx = self.notebook.index(self.notebook.select())
        if tab_idx == 0:
            url_or_id = self.single_url_var.get().strip()
            if not url_or_id:
                messagebox.showwarning("提示", "请输入抖音视频链接、分享文案或视频 ID。")
                return
            data_type = SINGLE_MODE_MAP[self.single_mode_var.get()]
            skip_existing = self.single_skip_var.get()
            download_only = self.single_download_var.get()
            coro_factory = lambda: run_single_video(url_or_id, data_type, download_only, skip_existing)
        else:
            custom_uid = self.custom_sec_uid_var.get().strip()
            if custom_uid:
                users = [{"sec_uid": custom_uid, "nickname": "指定用户", "videos": True, "comments": True, "replies": True}]
            else:
                sel_idx = self.user_combo.current()
                if sel_idx <= 0:
                    users = list(self._users_cache)
                else:
                    users = [self._users_cache[sel_idx - 1]]
            if not users:
                messagebox.showwarning("提示", "没有可用用户，请在 config.yaml 配置或填写 sec_uid。")
                return

            try:
                limit = int(self.user_limit_var.get().strip() or "0")
                if limit < 0:
                    raise ValueError
            except ValueError:
                messagebox.showwarning("提示", "限制视频数必须是非负整数。")
                return

            data_type = USER_MODE_MAP[self.user_mode_var.get()]
            skip_existing = self.user_skip_var.get()
            download_only = self.user_download_var.get()

            async def _run_users():
                if data_type == "all":
                    await run_all(users, limit, download_only, skip_existing)
                else:
                    runner = TaskRunner(data_type)
                    if download_only:
                        await runner.download(users)
                    else:
                        await runner.collect(users, limit, skip_existing)

            coro_factory = _run_users

        auto_site = self.auto_site_var.get()
        self._set_running(True, "采集中...")
        self._worker_thread = threading.Thread(
            target=self._run_worker,
            args=(coro_factory, auto_site),
            daemon=True,
        )
        self._worker_thread.start()

    def _run_worker(self, coro_factory, auto_site: bool):
        try:
            asyncio.run(coro_factory())
            site_built = False
            if auto_site:
                site_built = self._build_site_data()
            if site_built:
                _LOG_QUEUE.put(("done", (True, "采集并生成展示网页完成！\n可点击「打开展示网页」在浏览器查看，或点击「打开数据目录」查看 CSV。")))
            else:
                _LOG_QUEUE.put(("done", (True, "采集完成！可点击「打开数据目录」查看 CSV 结果。")))
        except CookieExpiredError as e:
            _LOG_QUEUE.put(("cookie_status", f"✗ Cookie 失效：{e}"))
            _LOG_QUEUE.put(("done", (False, f"Cookie 验证失败：\n{e}\n\n请重新设置 Cookie。")))
        except Exception as e:
            import traceback
            _LOG_QUEUE.put(("log", traceback.format_exc()))
            _LOG_QUEUE.put(("done", (False, f"运行出错：{e}")))
        finally:
            try:
                cleanup()
            except Exception:
                pass
            # 重置单例，防止下次 asyncio.run 创建新事件循环后复用旧 Lock
            DouyinAPI._instance = None
            SQLiteDatabase.close_all()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:
        pass
    DouyinGuiApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
