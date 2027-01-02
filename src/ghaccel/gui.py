"""Tkinter 图形界面（ghaccel-gui）。

相对早期单文件版本的改动：
- 数据来自 data/generated（由定时任务/CLI 维护），GUI 不再各自直连源站；
- 后台线程取数 + ``root.after`` 回主线程，避免卡界面；
- 写系统 hosts 走标记段替换（hosts_io.insert_block），不覆盖用户条目；
- 去掉会误改网卡的"netsh 自动设 DNS"，只保留清缓存/Winsock 重置与只读诊断；
- 更新检查指向本仓库（STOP-GithubFasterChina），不再是已废弃的旧名。
"""
from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from . import (__version__, config, dns_boost, doctor, hosts_io, parsers, pipeline,
               rescue, selftest, steam_proxy, verify)


class _TkQueueHandler(logging.Handler):
    """把日志投递到队列，由主线程定时取用渲染（线程安全）。"""

    def __init__(self, sink: queue.Queue):
        super().__init__()
        self.sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.sink.put_nowait(self.format(record))
        except Exception:  # noqa: BLE001
            pass


def _run_win(command: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(command, capture_output=True, text=True, shell=False, timeout=60)
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return 1, repr(exc)


class GitHubAccelApp:
    def __init__(self, root: tk.Tk, debug: bool = False):
        self.root = root
        self.debug = debug
        self.last_report: dict | None = None
        self._log_queue: queue.Queue = queue.Queue()
        self._setup_logging()
        root.title(f"{config.APP_NAME} v{__version__}" +
                   (" [开发者模式]" if debug else " [正式版]"))
        root.geometry("980x640")
        root.minsize(900, 560)

        self.sources = config.load_sources()
        self.status_var = tk.StringVar(value="就绪")
        self._test_queue: queue.Queue = queue.Queue()
        self._last_selftest: dict | None = None
        self._testing = False
        self._build_topbar()
        self._build_tabs()
        if hasattr(self, "dns_status_var"):
            try:
                self._refresh_dns_status()
            except Exception as exc:  # noqa: BLE001 - 状态展示失败不阻塞界面
                logging.getLogger(__name__).debug("DNS 加速状态刷新失败: %r", exc)
        if hasattr(self, "steam_status_var"):
            try:
                self._refresh_steam_status(detail=True)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).debug("Steam 反代状态刷新失败: %r", exc)
        self._load_preview()
        self.root.after(200, self._drain_log)

    def _setup_logging(self):
        level = logging.DEBUG if self.debug else logging.WARNING
        root_logger = logging.getLogger()
        root_logger.setLevel(level)
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%H:%M:%S")
        if self.debug:
            log_file = hosts_io.runtime_base() / "debug.log"
            file_handler = logging.FileHandler(log_file, encoding="utf-8")
            file_handler.setFormatter(fmt)
            root_logger.addHandler(file_handler)
            gui_handler = _TkQueueHandler(self._log_queue)
            gui_handler.setFormatter(fmt)
            root_logger.addHandler(gui_handler)
            logging.info("调试模式已开启，日志文件: %s", log_file)

    def _drain_log(self):
        widget = getattr(self, "log_text", None)
        if widget is not None:
            while True:
                try:
                    line = self._log_queue.get_nowait()
                except queue.Empty:
                    break
                widget.insert(tk.END, line + "\n")
                widget.see(tk.END)
        while True:
            try:
                msg = self._test_queue.get_nowait()
            except queue.Empty:
                break
            self.status_var.set(msg)
        self.root.after(200, self._drain_log)

    # ------------------------------------------------------------ 界面骨架
    def _build_topbar(self):
        bar = ttk.Frame(self.root, padding=(10, 6))
        bar.pack(fill=tk.X)
        is_admin = hosts_io.is_admin()
        admin_text = "管理员权限: 有" if is_admin else "管理员权限: 无（写入 hosts 会失败）"
        ttk.Label(bar, text=f"{config.APP_NAME} v{__version__}", font=("Arial", 12, "bold")).pack(side=tk.LEFT)
        mode_text = "开发者模式" if self.debug else "正式版"
        ttk.Label(bar, text=mode_text, foreground="#6a1b9a" if self.debug else "#555",
                  font=("Arial", 10, "bold")).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(bar, text=admin_text,
                  foreground="#2e7d32" if is_admin else "#c62828").pack(side=tk.LEFT, padx=(14, 0))
        danger_style = ttk.Style()
        danger_style.configure("Danger.TButton", font=("Arial", 10, "bold"),
                               foreground="#c62828")
        ttk.Button(bar, text="⚠ 紧急恢复", style="Danger.TButton",
                   command=self.rescue_async).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(bar, text="检查更新", command=self.check_updates).pack(side=tk.RIGHT)
        ttk.Button(bar, text="打开备份目录",
                   command=lambda: self._open_dir(hosts_io.backup_dir())).pack(side=tk.RIGHT, padx=6)

    def _build_tabs(self):
        nb = ttk.Notebook(self.root)
        nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 4))

        self.tab_github = self._make_hosts_tab(nb, "GitHub", "github_hosts")
        self.tab_steam = self._make_hosts_tab(nb, "Steam", "steam_hosts")
        self.tab_net = self._make_net_tab(nb)
        self.tab_dns = self._make_dns_tab(nb)
        self.tab_steam_proxy = self._make_steam_tab(nb)
        tabs = [(self.tab_github, "GitHub"), (self.tab_steam, "Steam"),
                (self.tab_net, "网络工具"), (self.tab_dns, "🌐 DNS 加速"),
                (self.tab_steam_proxy, "🛡 Steam 代理")]
        if self.debug:
            self.tab_test = self._make_selftest_tab(nb)
            tabs.append((self.tab_test, "🧪 开始测试"))
        self.tab_diag = self._make_diag_tab(nb)
        self.tab_about = self._make_about_tab(nb)
        tabs += [(self.tab_diag, "诊断"), (self.tab_about, "关于")]
        for tab, text in tabs:
            nb.add(tab, text=text)

        status = ttk.Frame(self.root, padding=(10, 4))
        status.pack(fill=tk.X, side=tk.BOTTOM)
        ttk.Label(status, textvariable=self.status_var, foreground="#555").pack(side=tk.LEFT)

    def _make_hosts_tab(self, nb, title: str, kind: str) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        tools = ttk.Frame(frame)
        tools.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(tools, text="获取最新数据", command=self.refresh_async).pack(side=tk.LEFT)
        ttk.Button(tools, text="应用到系统 hosts", command=self.apply_async).pack(side=tk.LEFT, padx=6)
        ttk.Button(tools, text="恢复原始 hosts",
                   command=self.restore_original).pack(side=tk.LEFT)

        text = scrolledtext.ScrolledText(frame, wrap=tk.NONE, font=("Consolas", 9))
        text.pack(fill=tk.BOTH, expand=True)
        setattr(self, f"text_{kind}", text)
        ttk.Label(frame, text=f"数据来源: data/generated/{kind}.txt（由云端定时任务维护）",
                  foreground="#777").pack(anchor=tk.W, pady=(6, 0))
        return frame

    def _make_net_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        top = ttk.Frame(frame)
        top.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(top, text="刷新 DNS 缓存", command=lambda: self.network_op("flush")).pack(side=tk.LEFT)
        ttk.Button(top, text="重置 Winsock", command=lambda: self.network_op("winsock")).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="运行诊断", command=self.diagnose_async).pack(side=tk.LEFT, padx=6)
        ttk.Button(top, text="复制 DNS 列表", command=self.copy_dns_list).pack(side=tk.RIGHT)
        if os.name != "nt":
            for child in top.winfo_children():
                if isinstance(child, ttk.Button) and child.cget("text") != "复制 DNS 列表":
                    child.configure(state="disabled")

        notebook = ttk.Notebook(frame)
        notebook.pack(fill=tk.BOTH, expand=True)
        nb_doh = ttk.Frame(notebook, padding=6)
        nb_dns = ttk.Frame(notebook, padding=6)

        self.doh_list = ttk.Treeview(nb_doh, columns=("status", "answers", "latency"), show="headings")
        for col, text in (("status", "状态"), ("answers", "解析结果"), ("latency", "延迟 ms")):
            self.doh_list.heading(col, text=text)
            self.doh_list.column(col, width=120)
        self.doh_list.pack(fill=tk.BOTH, expand=True)

        self.dns_list = ttk.Treeview(nb_dns, columns=("server", "status", "answers", "latency"),
                                     show="headings")
        for col, text in (("server", "服务器"), ("status", "状态"),
                          ("answers", "解析结果"), ("latency", "延迟 ms")):
            self.dns_list.heading(col, text=text)
            self.dns_list.column(col, width=110)
        self.dns_list.pack(fill=tk.BOTH, expand=True)

        notebook.add(nb_doh, text="DoH 端点")
        notebook.add(nb_dns, text="公共 DNS")
        return frame

    def _make_about_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=16)
        info = [
            (f"{config.APP_NAME} v{__version__}", ("Arial", 14, "bold")),
            ("从公开源定时拉取干净 IP、DoH 与 DNS，并在你的网络里真网验证。", ("Arial", 10)),
            ("", ("Arial", 6)),
        ]
        for text, font in info:
            ttk.Label(frame, text=text, font=font, justify=tk.LEFT).pack(anchor=tk.W)
        link = ttk.Label(frame, text=config.releases_page_url(), foreground="blue", cursor="hand2")
        link.pack(anchor=tk.W, pady=(6, 0))
        link.bind("<Button-1>", lambda _e: webbrowser.open(config.releases_page_url()))
        ttk.Label(frame, text="许可: MIT （见 LICENSE）\n构建: GitHub Actions 云端构建 windows exe 并发 Release",
                  foreground="#666").pack(anchor=tk.W, pady=(10, 0))
        return frame

    # ------------------------------------------------------------ 数据装载
    def _load_preview(self):
        for kind in ("github_hosts", "steam_hosts"):
            path = config.GENERATED_FILES[kind]
            widget = getattr(self, f"text_{kind}")
            widget.delete("1.0", tk.END)
            if path.exists():
                widget.insert(tk.END, path.read_text(encoding="utf-8"))
        self._refresh_net_lists()
        self._update_status()

    def _refresh_net_lists(self):
        doh_doc = config.GENERATED_FILES["doh"]
        dns_doc = config.GENERATED_FILES["dns"]
        for tree, path, key in ((self.doh_list, doh_doc, "endpoints"), (self.dns_list, dns_doc, "servers")):
            for row in tree.get_children():
                tree.delete(row)
        results = {}
        for path in (doh_doc, dns_doc):
            if path.exists():
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                    for r in doc.get("results", []):
                        results[r.get("id")] = r
                except Exception:  # noqa: BLE001
                    pass
        if doh_doc.exists():
            doc = json.loads(doh_doc.read_text(encoding="utf-8"))
            for ep in doc.get("endpoints", []):
                r = results.get(ep["id"], {})
                self.doh_list.insert("", tk.END, values=(
                    "OK" if r.get("ok") else "未测/失败", ",".join(r.get("answers", [])[:2]),
                    r.get("latency_ms", "")))
        if dns_doc.exists():
            doc = json.loads(dns_doc.read_text(encoding="utf-8"))
            for srv in doc.get("servers", []):
                r = results.get(srv["id"], {})
                self.dns_list.insert("", tk.END, values=(
                    srv["server"], "OK" if r.get("ok") else "未测/失败",
                    ",".join(r.get("ips", [])[:2]), r.get("latency_ms", "")))

    def _update_status(self):
        report = config.GENERATED_FILES["report"]
        stamp = ""
        if report.exists():
            mtime = datetime.fromtimestamp(report.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            stamp = f"数据验证于 {mtime}"
            try:
                summary = json.loads(report.read_text(encoding="utf-8")).get("summary", {})
                if summary:
                    stamp += (f" | hosts 可达率 {summary.get('hosts_reachable_ratio', '-')} "
                              f"DoH {summary.get('doh_ok_ratio', '-')} DNS {summary.get('dns_ok_ratio', '-')}")
            except Exception:  # noqa: BLE001
                pass
        self.status_var.set(stamp or "尚未拉取数据")

    # ------------------------------------------------------------ 异步动作
    def _busy(self, message: str):
        self.status_var.set(message)

    def refresh_async(self):
        self._busy("正在拉取并验证...")
        threading.Thread(target=self._do_refresh, daemon=True).start()

    def _do_refresh(self):
        try:
            result = pipeline.refresh(run_verify=True)
            self.root.after(0, self._on_refreshed, result)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, messagebox.showerror, "刷新失败", repr(exc))

    def _on_refreshed(self, result: dict):
        self._load_preview()
        missing = result.get("missing_required") or []
        if missing:
            messagebox.showwarning("数据不完整", f"缺少必需域名: {', '.join(missing)}")
        elif not result.get("ok", True):
            messagebox.showwarning("刷新异常", "部分源拉取失败，详见 data/generated/validation_report.json")
        else:
            self._busy("刷新完成")

    def apply_async(self):
        if not hosts_io.is_admin():
            messagebox.showwarning("权限不足", "写系统 hosts 需要管理员/root 权限。")
            return
        if not messagebox.askyesno("确认应用", "将把数据写入系统 hosts（先自动备份，只替换本工具段落）。继续？"):
            return
        self._busy("正在写入 hosts...")
        threading.Thread(target=self._do_apply, daemon=True).start()

    def _do_apply(self):
        try:
            from .cli import cmd_apply
            code = cmd_apply(argparse_namespace(what="both", hosts_path=None, dry_run=False))
            self.root.after(0, self._on_applied, code)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, messagebox.showerror, "应用失败", repr(exc))

    def _on_applied(self, code: int):
        if code == 0:
            self._busy("已写入 hosts（备份在 backup/ 目录）")
        else:
            self._busy(f"写入失败（code={code}）")

    def restore_original(self):
        original = hosts_io.backup_dir() / "hosts.original_backup"
        if not original.exists():
            messagebox.showwarning("无原始备份", "首次成功应用后才会生成原始备份。")
            return
        if messagebox.askyesno("确认恢复", "恢复从未被本工具修改的原始 hosts？"):
            try:
                hosts_io.restore(hosts_io.system_hosts_path(), original)
                self._busy("已恢复原始 hosts")
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("恢复失败", repr(exc))

    # ------------------------------------------------------------ 诊断
    # ------------------------------------------------------------ DNS 加速（窄隧道）
    def _make_dns_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        info = ("窄隧道只做 DNS/IP 定向加速：本地解析器把 GitHub / Steam 域名解析到已验证的干净 IP，\n"
                "其余域名走干净的公共 DNS。不转发流量、不设全局代理，可一键停用并还原系统 DNS。\n"
                "（边界说明：Windows 无「按进程指定 DNS」的原生能力，「只对 GitHub/Steam 生效」靠解析结果实现。）")
        ttk.Label(frame, text=info, wraplength=780, justify=tk.LEFT).pack(anchor=tk.W)
        self.dns_status_var = tk.StringVar(value="正在读取状态…")
        ttk.Label(frame, textvariable=self.dns_status_var,
                  font=("Arial", 11, "bold")).pack(anchor=tk.W, pady=(10, 4))
        btns = ttk.Frame(frame)
        btns.pack(anchor=tk.W)
        ttk.Button(btns, text="启用窄隧道",
                   command=self.dns_enable_async).pack(side=tk.LEFT)
        ttk.Button(btns, text="停用并还原 DNS",
                   command=self.dns_disable_async).pack(side=tk.LEFT, padx=8)
        self.dns_text = scrolledtext.ScrolledText(frame, wrap=tk.WORD,
                                                 font=("Consolas", 9), height=12)
        self.dns_text.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        return frame

    def _refresh_dns_status(self):
        try:
            st = dns_boost.status()
        except Exception as exc:  # noqa: BLE001
            self.dns_status_var.set(f"状态读取失败: {exc!r}")
            return
        listen = st.get("listen", {})
        if st.get("enabled"):
            txt = (f"已启用：udp://{listen.get('host')}:{listen.get('port')}｜"
                   f"固定干净 IP {st.get('pinned_count', 0)} 个域名｜"
                   f"上游公共 DNS {len(st.get('upstream_dns', []))} 个")
        else:
            txt = (f"未启用（待命：固定干净 IP {st.get('pinned_count', 0)} 个域名；"
                   f"系统 DNS 未被本工具修改）")
        self.dns_status_var.set(txt)
        self.dns_text.delete("1.0", tk.END)
        self.dns_text.insert(tk.END, json.dumps(st, ensure_ascii=False, indent=2) + "\n")

    def dns_enable_async(self):
        if getattr(self, "_dns_busy", False):
            return
        self._dns_busy = True
        self._busy("正在启用窄隧道（先自检解析器，通过后侧切系统 DNS）…")
        threading.Thread(target=self._do_dns_enable, daemon=True).start()

    def _do_dns_enable(self):
        try:
            rep = dns_boost.enable(log_fn=lambda m: self._test_queue.put(m))
            self.root.after(0, self._show_dns_enable, rep)
        except Exception as exc:  # noqa: BLE001
            self._dns_busy = False
            self.root.after(0, messagebox.showerror, "启用窄隧道失败", repr(exc))

    def _show_dns_enable(self, rep: dict):
        self._dns_busy = False
        self.dns_text.delete("1.0", tk.END)
        self.dns_text.insert(tk.END, dns_boost.render_text(rep))
        self._refresh_dns_status()
        self._busy("窄隧道：" + ("已启用" if rep.get("ok") else "启用失败"))
        if not rep.get("ok"):
            messagebox.showwarning(
                "窄隧道启用失败",
                "系统 DNS 未做改动（安全顺序：解析器自检通过才会切换）。\n\n"
                f"{rep.get('error')}")

    def dns_disable_async(self):
        if getattr(self, "_dns_busy", False):
            return
        self._dns_busy = True
        self._busy("正在停用窄隧道并还原系统 DNS…")
        threading.Thread(target=self._do_dns_disable, daemon=True).start()

    def _do_dns_disable(self):
        try:
            rep = dns_boost.disable(log_fn=lambda m: self._test_queue.put(m))
            self.root.after(0, self._show_dns_disable, rep)
        except Exception as exc:  # noqa: BLE001
            self._dns_busy = False
            self.root.after(0, messagebox.showerror, "停用窄隧道失败", repr(exc))

    def _show_dns_disable(self, rep: dict):
        self._dns_busy = False
        self.dns_text.delete("1.0", tk.END)
        self.dns_text.insert(tk.END, dns_boost.render_text(rep))
        self._refresh_dns_status()
        self._busy("窄隧道：" + ("已停用" if rep.get("ok") else "停用异常"))
        if not rep.get("ok"):
            messagebox.showerror("停用窄隧道异常", "请改用「⚠ 紧急恢复」或手动检查网络连接属性。")

    # ------------------------------------------------------------ Steam 本地反代
    def _make_steam_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        info = ("Steam 本地反代（类 Steam++）：白名单域名经 hosts 指向本机，本程序做 TLS 终止，\n"
                "再按 Host 路由到干净 IP（出站不带 SNI）。默认关闭；只代理白名单域名，其余流量不碰。\n"
                "启用需管理员权限并让系统信任本机 CA；v1 仅支持 HTTP/1.1（不转 WebSocket）。")
        ttk.Label(frame, text=info, wraplength=820, justify=tk.LEFT).pack(anchor=tk.W)
        self.steam_status_var = tk.StringVar(value="正在读取状态…")
        ttk.Label(frame, textvariable=self.steam_status_var,
                  font=("Arial", 11, "bold")).pack(anchor=tk.W, pady=(10, 4))
        btns = ttk.Frame(frame)
        btns.pack(anchor=tk.W)
        ttk.Button(btns, text="测速", command=self.steam_speed_async).pack(side=tk.LEFT)
        ttk.Button(btns, text="启用反代",
                   command=self.steam_enable_async).pack(side=tk.LEFT, padx=8)
        ttk.Button(btns, text="停用并还原 hosts",
                   command=self.steam_disable_async).pack(side=tk.LEFT)
        if os.name != "nt":
            for child in btns.winfo_children():
                if isinstance(child, ttk.Button):
                    child.configure(state="disabled")
        self.steam_text = scrolledtext.ScrolledText(frame, wrap=tk.WORD,
                                                   font=("Consolas", 9), height=12)
        self.steam_text.pack(fill=tk.BOTH, expand=True, pady=(8, 0))
        return frame

    def _steam_cfg(self) -> dict:
        try:
            return steam_proxy.load_config()
        except Exception:  # noqa: BLE001 - 配置缺失时给界面留个可读兜底
            return {"domains": [], "listen_host": "-", "listen_port": "-"}

    def _refresh_steam_status(self, detail: bool = False):
        try:
            st = steam_proxy.status(self._steam_cfg())
        except Exception as exc:  # noqa: BLE001
            self.steam_status_var.set(f"状态读取失败: {exc!r}")
            return
        running = getattr(self, "_steam_server", None) is not None
        self.steam_status_var.set(
            f"{'运行中' if running else '未启用'}｜"
            f"hosts 段 {'在' if st['hosts_block_present'] else '无'}｜"
            f"CA {'已生成' if st['ca_ready'] else '未生成'}｜"
            f"白名单 {len(st['domains'])} 域｜"
            f"监听 {st['listen']['host']}:{st['listen']['port']}")
        if detail:
            self.steam_text.delete("1.0", tk.END)
            self.steam_text.insert(tk.END, json.dumps(st, ensure_ascii=False, indent=2) + "\n")

    def steam_speed_async(self):
        if getattr(self, "_steam_busy", False):
            return
        self._steam_busy = True
        self._busy("正在对候选上游逐个 GET 实测…")
        threading.Thread(target=self._do_steam_speed, daemon=True).start()

    def _do_steam_speed(self):
        try:
            doc = steam_proxy.speed(self._steam_cfg(),
                                    log_fn=lambda m: self._test_queue.put(m))
            self.root.after(0, self._show_steam_speed, doc)
        except Exception as exc:  # noqa: BLE001
            self._steam_busy = False
            self.root.after(0, messagebox.showerror, "Steam 测速失败", repr(exc))

    def _show_steam_speed(self, doc: dict):
        self._steam_busy = False
        lines = [f"[{doc['measured_at']}] path={doc['path']}"]
        for domain, ip in sorted(doc["best"].items()):
            row = next(r for r in doc["rows"] if r["domain"] == domain and r["ip"] == ip)
            lines.append(f"{domain:<38} -> {ip:<16} status={row.get('status')} "
                         f"body_len={row.get('body_len')} {row.get('latency_ms')}ms")
        if not doc["best"]:
            lines.append("（没有可用上游）")
        self.steam_text.delete("1.0", tk.END)
        self.steam_text.insert(tk.END, "\n".join(lines) + "\n")
        self._busy("Steam 测速完成")
        self._refresh_steam_status()

    def steam_enable_async(self):
        if getattr(self, "_steam_busy", False) or getattr(self, "_steam_server", None):
            return
        self._steam_busy = True
        self._busy("正在启用 Steam 反代（CA→hosts→监听）…")
        threading.Thread(target=self._do_steam_enable, daemon=True).start()

    def _do_steam_enable(self):
        cfg = self._steam_cfg()
        try:
            if not hosts_io.is_admin():
                raise PermissionError("需要管理员/root 权限（写 hosts + 监听端口）")
            ca = steam_proxy.ensure_ca(cfg, log_fn=lambda m: self._test_queue.put(m))
            if not ca["ok"]:
                raise RuntimeError(ca["error"])
            hint = steam_proxy.trust_ca(cfg, log_fn=lambda m: self._test_queue.put(m)).get("hint", "")
            inj = steam_proxy.inject_hosts(cfg, log_fn=lambda m: self._test_queue.put(m))
            srv = steam_proxy.start_server(cfg, log_fn=lambda m: self._test_queue.put(m))
            self._steam_server = srv
            self.root.after(0, self._show_steam_enabled, {"ok": True, "hint": hint,
                                                         "inject": inj,
                                                         "listen": f"{srv.host}:{srv.port}"})
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, self._show_steam_error, "启用 Steam 反代失败", repr(exc))

    def _show_steam_enabled(self, rep: dict):
        self._steam_busy = False
        text = [f"已启用：https://{rep['listen']}/（Ctrl+C 不适用 GUI，点「停用并还原 hosts」）",
                rep.get("hint") or ""]
        self.steam_text.delete("1.0", tk.END)
        self.steam_text.insert(tk.END, "\n".join(text) + "\n")
        self._busy("Steam 反代：已启用")
        self._refresh_steam_status()

    def steam_disable_async(self):
        if getattr(self, "_steam_busy", False):
            return
        self._steam_busy = True
        self._busy("正在停用 Steam 反代并还原 hosts…")
        threading.Thread(target=self._do_steam_disable, daemon=True).start()

    def _do_steam_disable(self):
        cfg = self._steam_cfg()
        try:
            srv = getattr(self, "_steam_server", None)
            if srv is not None:
                srv.shutdown()
                self._steam_server = None
            rep = steam_proxy.restore_hosts(cfg, log_fn=lambda m: self._test_queue.put(m))
            self.root.after(0, self._show_steam_disabled, rep)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, self._show_steam_error, "停用 Steam 反代异常", repr(exc))

    def _show_steam_disabled(self, rep: dict):
        self._steam_busy = False
        self.steam_text.delete("1.0", tk.END)
        self.steam_text.insert(tk.END, "已停用并移除 hosts 注入段。\n")
        self._busy("Steam 反代：" + ("已停用" if rep.get("ok") else "停用异常"))
        self._refresh_steam_status()

    def _show_steam_error(self, title: str, detail: str):
        self._steam_busy = False
        messagebox.showerror(title, detail)
        self._busy(title)

    # ------------------------------------------------------------ 自动化测试（开发者模式）
    def _make_selftest_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        tools = ttk.Frame(frame)
        tools.pack(fill=tk.X, pady=(0, 8))
        self._deep_var = tk.BooleanVar(value=False)
        ttk.Button(tools, text="▶ 开始测试",
                   command=self.selftest_async).pack(side=tk.LEFT)
        ttk.Checkbutton(tools, text="追加完整真网验证（较慢）",
                        variable=self._deep_var).pack(side=tk.LEFT, padx=12)
        ttk.Button(tools, text="复制文本报告",
                   command=self.copy_selftest_text).pack(side=tk.LEFT, padx=6)
        ttk.Button(tools, text="复制 JSON",
                   command=self.copy_selftest_json).pack(side=tk.LEFT)
        ttk.Button(tools, text="导出…",
                   command=self.export_selftest).pack(side=tk.LEFT, padx=6)

        ttk.Label(frame, text="测试报告（结论 OK = 无失败项；可直接复制粘贴给维护者/agent）",
                  font=("Arial", 9, "bold")).pack(anchor=tk.W)
        self.selftest_text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, font=("Consolas", 9))
        self.selftest_text.pack(fill=tk.BOTH, expand=True, pady=(4, 6))
        self.selftest_text.insert(tk.END, "点「▶ 开始测试」开跑：依次检查可用性 / 数据获取 / HTTP 状态码 / 报错。\n")
        return frame

    def selftest_async(self):
        if self._testing:
            return
        self._testing = True
        self.selftest_text.delete("1.0", tk.END)
        self._busy("正在跑自动化测试…")
        threading.Thread(target=self._do_selftest, daemon=True).start()

    def _do_selftest(self):
        try:
            rep = selftest.run_selftest(deep=self._deep_var.get(),
                                        progress=lambda m: self._test_queue.put(m))
            self.root.after(0, self._show_selftest, rep)
        except Exception as exc:  # noqa: BLE001
            self._testing = False
            self.root.after(0, messagebox.showerror, "自动测试失败", repr(exc))

    def _show_selftest(self, rep: dict):
        self._last_selftest = rep
        self._testing = False
        self.selftest_text.delete("1.0", tk.END)
        self.selftest_text.insert(tk.END, selftest.render_text(rep))
        s = rep["summary"]
        self._busy(f"测试完成：通过 {s['passed']} / 失败 {s['failed']} / 警告 {s['warned']}")
        if not s["ok"]:
            messagebox.showwarning("测试完成：存在失败项",
                                   f"通过 {s['passed']} / 失败 {s['failed']} / 警告 {s['warned']}。\n"
                                   "报告里每项都写了错误原文与状态码，可直接定位修复。")

    def _require_selftest(self) -> bool:
        if self._last_selftest is None:
            messagebox.showinfo("提示", "请先点「▶ 开始测试」生成报告。")
            return False
        return True

    def copy_selftest_text(self):
        if not self._require_selftest():
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(selftest.render_text(self._last_selftest))
        self._busy("文本报告已复制到剪贴板")

    def copy_selftest_json(self):
        if not self._require_selftest():
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(selftest.to_json(self._last_selftest))
        self._busy("JSON 报告已复制到剪贴板")

    def export_selftest(self):
        if not self._require_selftest():
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".json",
            initialfile=f"ghaccel-selftest-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON 报告", "*.json"), ("文本报告", "*.txt")])
        if not path:
            return
        content = (selftest.to_json(self._last_selftest) if path.lower().endswith(".json")
                   else selftest.render_text(self._last_selftest))
        Path(path).write_text(content, encoding="utf-8")
        self._busy(f"报告已导出: {path}")

    def _make_diag_tab(self, nb) -> ttk.Frame:
        frame = ttk.Frame(nb, padding=10)
        tools = ttk.Frame(frame)
        tools.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(tools, text="快速自检", command=lambda: self.doctor_async(False)).pack(side=tk.LEFT)
        ttk.Button(tools, text="深度验证", command=lambda: self.doctor_async(True)).pack(side=tk.LEFT, padx=6)
        ttk.Button(tools, text="复制 JSON", command=self.copy_report).pack(side=tk.LEFT, padx=6)
        ttk.Button(tools, text="导出 JSON…", command=self.export_report).pack(side=tk.LEFT)

        ttk.Label(frame, text="自检报告（可直接导出/复制给排查方）", font=("Arial", 9, "bold")).pack(anchor=tk.W)
        self.report_text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, font=("Consolas", 9))
        self.report_text.pack(fill=tk.BOTH, expand=True, pady=(4, 8))

        ttk.Label(frame, text="运行日志（调试模式）", font=("Arial", 9, "bold")).pack(anchor=tk.W)
        self.log_text = scrolledtext.ScrolledText(frame, wrap=tk.NONE, font=("Consolas", 8),
                                                  height=8, foreground="#333")
        self.log_text.pack(fill=tk.BOTH, expand=False)
        if not self.debug:
            self.log_text.insert(tk.END, "非调试模式：日志仅 WARNING 以上且不落盘。\n"
                                         "用 GithubFaster-Debug.exe 或 --debug 启动可看完整日志。\n")
        return frame

    def doctor_async(self, deep: bool):
        self._busy("正在自检…")
        threading.Thread(target=self._do_doctor, args=(deep,), daemon=True).start()

    def _do_doctor(self, deep: bool):
        try:
            rep = doctor.collect(deep=deep, log=lambda *a: None)
            self.root.after(0, self._show_report, rep)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, messagebox.showerror, "自检失败", repr(exc))

    def _show_report(self, rep: dict):
        self.last_report = rep
        self.report_text.delete("1.0", tk.END)
        self.report_text.insert(tk.END, doctor.render_text(rep))
        self._busy("自检完成" + ("（深度）" if rep.get("deep_verification") else ""))

    def copy_report(self):
        if not self.last_report:
            messagebox.showinfo("提示", "请先运行一次自检。")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(json.dumps(self.last_report, ensure_ascii=False, indent=2))
        self._busy("JSON 报告已复制到剪贴板")

    def export_report(self):
        if not self.last_report:
            messagebox.showinfo("提示", "请先运行一次自检。")
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".json",
            initialfile=f"ghaccel-report-{datetime.now():%Y%m%d-%H%M%S}.json",
            filetypes=[("JSON", "*.json")])
        if path:
            Path(path).write_text(
                json.dumps(self.last_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            self._busy(f"报告已导出: {path}")

    # ------------------------------------------------------------ 网络工具
    def network_op(self, op: str):
        if os.name != "nt":
            messagebox.showinfo("仅 Windows", "该操作仅在 Windows 上可用。")
            return
        if not hosts_io.is_admin():
            messagebox.showwarning("权限不足", "需要管理员权限。")
            return
        if op == "flush":
            code, out = _run_win(["ipconfig", "/flushdns"])
            messagebox.showinfo("刷新 DNS 缓存", (out or "完成").strip() or f"退出码 {code}")
        elif op == "winsock":
            if not messagebox.askyesno("确认重置", "重置 Winsock 后可能需要重启，继续？"):
                return
            code, out = _run_win(["netsh", "winsock", "reset"])
            messagebox.showinfo("重置 Winsock", f"退出码 {code}\n{(out or '').strip()}")

    def copy_dns_list(self):
        doc = config.GENERATED_FILES["dns"]
        if not doc.exists():
            return
        servers = [s["server"] for s in json.loads(doc.read_text(encoding="utf-8")).get("servers", [])]
        self.root.clipboard_clear()
        self.root.clipboard_append(", ".join(servers))
        self._busy("已复制 DNS 列表到剪贴板")

    def diagnose_async(self):
        self._busy("正在当前网络做验证...")
        threading.Thread(target=self._do_diagnose, daemon=True).start()

    def _do_diagnose(self):
        try:
            cfg = config.load_sources()
            entries: dict[str, list[str]] = {}
            for name in ("github_hosts", "steam_hosts"):
                path = config.GENERATED_FILES[name]
                if path.exists():
                    entries = parsers.merge_entries(entries, parsers.parse_hosts(path.read_text(encoding="utf-8")))
            checked = verify.pick_checked_domains(cfg, entries)
            report = verify.verify_all(cfg, entries, checked,
                                       cfg.get("doh", {}).get("endpoints", []),
                                       cfg.get("dns", {}).get("servers", []))
            self.root.after(0, self._show_diagnosis, report)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, messagebox.showerror, "诊断失败", repr(exc))

    def _show_diagnosis(self, report: dict):
        config.GENERATED_FILES["report"].write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        h, d, n = report["hosts"], report["doh"], report["dns"]
        messagebox.showinfo("当前网络验证结果",
                            f"hosts 可达: {h['reachable']}/{h['checked']}\n"
                            f"DoH 可用: {d['ok']}/{d['total']}\n"
                            f"DNS 可用: {n['ok']}/{n['total']}\n\n"
                            f"报告: {config.GENERATED_FILES['report']}")

    # ------------------------------------------------------------ 其它
    def check_updates(self):
        try:
            payload = net_json(config.releases_api_url())
            latest = str(payload.get("tag_name", "")).lstrip("v")
            if latest and latest != __version__:
                if messagebox.askyesno("发现新版本",
                                       f"当前 v{__version__}，最新 v{latest}。\n前往下载页？"):
                    webbrowser.open(config.releases_page_url())
            else:
                messagebox.showinfo("检查更新", f"已是最新版本 v{__version__}")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("检查更新失败", repr(exc))

    # ------------------------------------------------------------ 紧急恢复
    def rescue_async(self):
        if os.name != "nt":
            messagebox.showinfo("仅 Windows", "安全模式动作仅在 Windows 上可用。")
            return
        if not hosts_io.is_admin():
            messagebox.showwarning("权限不足", "安全模式需要管理员权限（还原 hosts、结束进程、改系统代理）。")
            return
        if not messagebox.askyesno(
                "确认执行紧急恢复",
                "将立即执行：\n"
                "1) hosts 还原为原始备份（找不到则用最近一次备份）\n"
                "2) 结束常见代理客户端进程\n"
                "3) 关闭 Windows 系统代理\n"
                "4) 在线网卡 DNS 恢复 DHCP、重置 Winsock、刷新 DNS\n\n"
                "用于「误调导致断网」时一键拉回。继续？"):
            return
        self._busy("正在执行安全模式…")
        threading.Thread(target=self._do_rescue, daemon=True).start()

    def _do_rescue(self):
        try:
            rep = rescue.run_rescue(log=lambda *a: None)
            self.root.after(0, self._show_rescue, rep)
        except Exception as exc:  # noqa: BLE001
            self.root.after(0, messagebox.showerror, "紧急恢复失败", repr(exc))

    def _show_rescue(self, rep: dict):
        messagebox.showinfo("紧急恢复结果", rescue.render_text(rep))
        self._busy("安全模式流程结束")

    def _open_dir(self, path: Path):
        try:
            if os.name == "nt":
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.run(["open", str(path)])
            else:
                subprocess.run(["xdg-open", str(path)])
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("无法打开目录", repr(exc))


def net_json(url: str) -> dict:
    from . import net
    return net.http_get_json(url)


def argparse_namespace(**kwargs):
    class _NS:
        pass
    ns = _NS()
    for k, v in kwargs.items():
        setattr(ns, k, v)
    return ns


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    # 开发者模式判定与 CLI/环境变量统一：--dev/--debug、GHACCEL_DEV=1、exe 名含 debug
    debug = config.dev_mode(args)
    # 正式（静默）版在 Windows 下自提权；调试版不自动提权，方便直接看日志排查
    if (os.name == "nt" and not hosts_io.is_admin() and getattr(sys, "frozen", False)
            and not debug):
        import ctypes
        ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, " ".join(sys.argv),
                                            None, 1)
        return 0
    root = tk.Tk()
    GitHubAccelApp(root, debug=debug)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
