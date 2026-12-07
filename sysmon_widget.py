# -*- coding: utf-8 -*-
"""
SysMon —— 系统性能监视小部件
把类似"任务管理器-性能"页的数据(CPU/内存/磁盘/网络)显示在一个
无边框悬浮面板上, 默认吸附在任务栏上方, 可拖动、可置顶、可开机自启。

依赖: psutil  (pip install psutil)
运行: pythonw sysmon_widget.py
"""
import ctypes
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

import tkinter as tk
import psutil

APP_NAME = "SysMon"
HISTORY_LEN = 90            # 折线图保留的采样点数
CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sysmon_config.json")
STARTUP_DIR_NAME = "sysmon_autostart.bat"

BG      = "#161b22"
FG      = "#c9d1d9"
DIM     = "#8b949e"
CPU_C   = "#58a6ff"
MEM_C   = "#3fb950"
DISK_C  = "#d29922"
NET_C   = "#bc8cff"
GPU_C   = "#f778ba"
GRID_C  = "#30363d"

FONT_TITLE = ("Microsoft YaHei UI", 9, "bold")
FONT_SMALL = ("Consolas", 9)
FONT_TINY  = ("Consolas", 8)


# ---------------------------------------------------------------- 工具函数
def screen_and_taskbar():
    """返回 (屏幕宽, 屏幕高, 工作区矩形)。工作区底部与屏幕底部的差即任务栏高度。"""
    user32 = ctypes.windll.user32

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    r = RECT()
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
    return sw, sh, (r.left, r.top, r.right, r.bottom)


def ensure_single_instance():
    """若已有实例在运行则退出。注意必须 use_last_error, 否则检测不到已存在的互斥体。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
    handle = kernel32.CreateMutexW(None, False, "SysMon_SingleInstance_Mutex")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        sys.exit(0)
    return handle  # 保持引用, 防止句柄被回收


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        pass


def startup_bat_path():
    startup = os.path.join(os.environ.get("APPDATA", ""),
                           r"Microsoft\Windows\Start Menu\Programs\Startup")
    return os.path.join(startup, STARTUP_DIR_NAME)


def toggle_autostart():
    p = startup_bat_path()
    if os.path.exists(p):
        os.remove(p)
        return False
    script = os.path.abspath(__file__)
    content = (f'@echo off\r\nstart "" pythonw "{script}"\r\n')
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    return True


def fmt_bytes(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024


def fmt_speed(n):
    return fmt_bytes(n) + "/s"


class GPUMonitor:
    """GPU 数据采集: 优先 nvidia-smi, 其次 Windows PDH 计数器, 都没有则返回 None。"""

    def __init__(self):
        self.nvsmi = shutil.which("nvidia-smi")
        self._cache = None
        self._cache_t = 0.0
        self._pdh = None
        if not self.nvsmi:
            self._pdh = self._init_pdh()

    # ---- NVIDIA ----
    def _sample_nvidia(self):
        try:
            out = subprocess.run(
                [self.nvsmi,
                 "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=3,
                creationflags=0x08000000).stdout
            gpus = []
            for line in out.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) >= 3:
                    gpus.append({
                        "util": float(parts[0]),
                        "mem_used": float(parts[1]) / 1024,   # GiB
                        "mem_total": float(parts[2]) / 1024,  # GiB
                        "temp": float(parts[3]) if len(parts) > 3 and parts[3] not in ("", "N/A") else None,
                    })
            return gpus or None
        except Exception:
            return None

    # ---- PDH 回退 ----
    def _init_pdh(self):
        try:
            pdh = ctypes.WinDLL("Pdh.dll")
            query = ctypes.wintypes.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
                return None
            handles = []
            for path in (r"\GPU Engine(0)\Utilization Percentage",
                         r"\GPU Adapter Memory(0)\Dedicated Usage",
                         r"\GPU Local Adapter Memory(0)\Local Usage"):
                h = ctypes.wintypes.HANDLE()
                if pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(h)) == 0:
                    handles.append(h)
            if not handles:
                return None
            return {"pdh": pdh, "query": query, "handles": handles}
        except Exception:
            return None

    def _sample_pdh(self):
        if not self._pdh:
            return None
        try:
            pdh = self._pdh["pdh"]
            query = self._pdh["query"]
            handles = self._pdh["handles"]

            class CVal(ctypes.Structure):
                _fields_ = [("CStatus", ctypes.c_ulong), ("_pad", ctypes.c_byte * 4),
                            ("doubleVal", ctypes.c_double)]

            pdh.PdhCollectQueryData(query)
            vals = []
            for h in handles:
                v = CVal()
                t = ctypes.wintypes.DWORD()
                if pdh.PdhGetFormattedCounterValue(h, 0x200, ctypes.byref(t), ctypes.byref(v)) == 0:
                    vals.append(v.doubleVal)
                else:
                    vals.append(0.0)
            # 顺序: util, dedicated(GiB), shared(GiB)
            util = vals[0] if len(vals) > 0 else 0.0
            ded = vals[1] / (1024 ** 3) if len(vals) > 1 else 0.0
            shared = vals[2] / (1024 ** 3) if len(vals) > 2 else 0.0
            # PDH 无法获知显存总量与温度
            return [{"util": util, "mem_used": ded + shared,
                     "mem_total": 0.0, "temp": None}]
        except Exception:
            return None

    def sample(self):
        now = time.time()
        if self._cache is not None and now - self._cache_t < 2.0:
            return self._cache
        gpus = self._sample_nvidia() if self.nvsmi else self._sample_pdh()
        self._cache, self._cache_t = gpus, now
        return gpus


# ---------------------------------------------------------------- 主窗口
class Sparkline:
    """画在 Canvas 上的迷你折线图。"""

    def __init__(self, parent, width, height, color):
        self.w, self.h, self.color = width, height, color
        self.data = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self.cv = tk.Canvas(parent, width=width, height=height,
                            bg=BG, highlightthickness=0)

    def push(self, value):
        self.data.append(max(0.0, min(100.0, value)))

    def redraw(self):
        cv = self.cv
        cv.delete("all")
        n = len(self.data)
        step = self.w / (n - 1)
        pts = []
        for i, v in enumerate(self.data):
            y = self.h - 2 - (v / 100.0) * (self.h - 4)
            pts.append((i * step, y))
        flat = [c for p in pts for c in p]
        # 曲线以上 = 空闲部分, 用白色填充 (深色背景下更明显)
        cv.create_polygon(flat + [self.w, 0, 0, 0], fill="#ffffff", outline="")
        # 曲线以下 = 已用部分, 用指标色填充
        cv.create_polygon(flat + [self.w, self.h, 0, self.h],
                          fill=self.color, outline="")
        cv.create_line(*flat, fill=self.color, width=2)


class SysMonApp:
    def __init__(self):
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.overrideredirect(True)          # 无边框悬浮面板
        self.root.attributes("-alpha", self.cfg.get("alpha", 0.92))
        self.pinned = self.cfg.get("pinned", True)   # 默认置顶
        # Alt+F4 / 关闭 = 收起到系统托盘; 只有右键菜单"退出"才彻底关闭释放
        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self.update_ms = self.cfg.get("update_ms", 1000)
        self.root.attributes("-topmost", self.pinned)
        self._actions = queue.Queue()
        self._tray = None

        # 性能计数器
        psutil.cpu_percent(interval=None)
        self.prev_net = psutil.net_io_counters()
        self.prev_net_t = time.time()
        self.boot_time = psutil.boot_time()
        self.gpu = GPUMonitor()
        self.gpu_data = None

        self._build_ui()

        # 位置: 优先用保存的位置, 否则吸附任务栏上方右侧
        sw, sh, wa = screen_and_taskbar()
        pos = self.cfg.get("pos")
        if pos is None:
            x = wa[2] - self.width - 8
            y = wa[3] - self.height - 4          # 任务栏正上方
        else:
            x, y = pos
        self.root.geometry(f"{self.width}x{self.height}+{x}+{y}")

        self._drag_off = None
        self._update()
        self._bind_events()
        self._start_tray()
        self._poll_actions()

    # ---------------- UI ----------------
    def _build_ui(self):
        w = 230
        row_h = 34
        graph_w = w - 14
        self.rows = {}

        outer = tk.Frame(self.root, bg=BG, padx=8, pady=6)
        outer.pack(fill="both", expand=True)

        # 标题栏: 可拖动 + 📌 置顶切换 + ✕ 收起到托盘
        bar = tk.Frame(outer, bg=BG)
        bar.pack(fill="x")
        tk.Label(bar, text="SysMon · 性能", bg=BG, fg=FG,
                 font=FONT_TITLE).pack(side="left")
        hide_btn = tk.Label(bar, text="✕", bg=BG, fg=DIM,
                            font=("Segoe UI", 10, "bold"), padx=5)
        hide_btn.pack(side="right")
        hide_btn.bind("<Button-1>", lambda e: self._hide_to_tray())
        hide_btn.bind("<Enter>", lambda e: hide_btn.config(fg="#f85149"))
        hide_btn.bind("<Leave>", lambda e: hide_btn.config(fg=DIM))
        self.pin_btn = tk.Label(bar, text="📌", bg=BG, fg=CPU_C,
                                font=("Segoe UI", 10), padx=5)
        self.pin_btn.pack(side="right")
        self.pin_btn.bind("<Button-1>", lambda e: self.toggle_pin())
        self._update_pin_btn()
        self.drag_bar = bar

        def make_row(key, name, color, sub_fn):
            f = tk.Frame(outer, bg=BG)
            f.pack(fill="x", pady=(6, 0))
            head = tk.Frame(f, bg=BG)
            head.pack(fill="x")
            tk.Label(head, text=name, bg=BG, fg=color,
                     font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
            val = tk.Label(head, text="--", bg=BG, fg=FG, font=FONT_SMALL)
            val.pack(side="right")
            spark = Sparkline(f, graph_w, 20, color)
            spark.cv.pack(fill="x", pady=(1, 0))
            self.rows[key] = {"val": val, "spark": spark, "sub_fn": sub_fn}
            return f

        make_row("cpu",  "CPU",  CPU_C,  lambda: f"{psutil.cpu_count()} 核")
        make_row("gpu",  "GPU",  GPU_C,  lambda: "")
        make_row("mem",  "内存", MEM_C,  lambda: fmt_bytes(self.vm.used) + " / " + fmt_bytes(self.vm.total))
        make_row("disk", "磁盘", DISK_C, lambda: f"剩余 {fmt_bytes(self.du.free)}")
        make_row("net",  "网络", NET_C,  lambda: f"↓{fmt_speed(self.rx)}  ↑{fmt_speed(self.tx)}")

        self.status = tk.Label(outer, text="", bg=BG, fg=DIM, font=FONT_TINY,
                               anchor="w")
        self.status.pack(fill="x", pady=(6, 0))

        # 先撑开以测量尺寸
        self.root.update_idletasks()
        self.root.geometry("")
        w = max(w, self.root.winfo_reqwidth())
        h = self.root.winfo_reqheight()
        self.width, self.height = w + 4, h

    def _bind_events(self):
        self.root.bind("<ButtonPress-1>", self._drag_start)
        self.root.bind("<B1-Motion>", self._drag_move)
        self.root.bind("<ButtonRelease-1>", self._drag_end)
        self.root.bind("<Button-3>", self._show_menu)
        self.root.bind("<Button-2>", self._show_menu)

        self.menu = tk.Menu(self.root, tearoff=0, bg="#21262d", fg=FG,
                            activebackground=CPU_C, activeforeground="#fff",
                            font=("Microsoft YaHei UI", 9))
        self.menu.add_command(label="📌 置顶切换", command=self.toggle_pin)
        self.menu.add_command(label="🙈 隐藏面板到托盘", command=self._hide_to_tray)
        self.menu.add_separator()
        m_pos = tk.Menu(self.menu, tearoff=0, bg="#21262d", fg=FG,
                        activebackground=CPU_C, activeforeground="#fff")
        m_pos.add_command(label="吸附到任务栏上方(右下角)", command=self.snap_taskbar)
        m_pos.add_command(label="吸附到任务栏上方(左下角)", command=self.snap_taskbar_left)
        self.menu.add_cascade(label="位置", menu=m_pos)
        self.menu.add_separator()
        m_int = tk.Menu(self.menu, tearoff=0, bg="#21262d", fg=FG,
                        activebackground=CPU_C, activeforeground="#fff")
        for ms, name in ((500, "0.5 秒"), (1000, "1 秒"), (2000, "2 秒"), (5000, "5 秒")):
            m_int.add_command(label=name, command=lambda m=ms: self.set_interval(m))
        self.menu.add_cascade(label="刷新间隔", menu=m_int)
        m_alpha = tk.Menu(self.menu, tearoff=0, bg="#21262d", fg=FG,
                          activebackground=CPU_C, activeforeground="#fff")
        for a in (1.0, 0.92, 0.8, 0.65):
            m_alpha.add_command(label=f"{int(a*100)}%", command=lambda a=a: self.set_alpha(a))
        self.menu.add_cascade(label="不透明度", menu=m_alpha)
        self.menu.add_separator()
        self.auto_var = tk.BooleanVar(value=os.path.exists(startup_bat_path()))
        self.menu.add_checkbutton(label="开机自动启动", variable=self.auto_var,
                                  command=self._do_autostart)
        self.menu.add_separator()
        self.menu.add_command(label="退出（彻底关闭）", command=self._quit)

    # ---------------- 交互 ----------------
    def _drag_start(self, e):
        self._drag_off = (e.x_root - self.root.winfo_x(),
                          e.y_root - self.root.winfo_y())

    def _drag_move(self, e):
        if self._drag_off:
            x = e.x_root - self._drag_off[0]
            y = e.y_root - self._drag_off[1]
            self.root.geometry(f"+{x}+{y}")

    def _drag_end(self, e):
        self._drag_off = None
        self._save_pos()

    def _save_pos(self):
        self.cfg["pos"] = [self.root.winfo_x(), self.root.winfo_y()]
        save_config(self.cfg)

    def toggle_pin(self):
        self.pinned = not self.pinned
        self.root.attributes("-topmost", self.pinned)
        self._update_pin_btn()
        self.cfg["pinned"] = self.pinned
        save_config(self.cfg)

    def _update_pin_btn(self):
        """置顶按钮状态: 亮蓝=已置顶, 暗灰=未置顶"""
        if hasattr(self, "pin_btn"):
            self.pin_btn.config(fg=CPU_C if self.pinned else DIM)

    def _hide_to_tray(self):
        """面板收进系统托盘(通知区域), 双击托盘图标恢复"""
        self._save_pos()
        self.root.withdraw()

    def toggle_panel(self):
        if self.root.state() == "withdrawn":
            self.root.deiconify()
            self.root.lift()
        else:
            self.root.withdraw()

    def _snap(self, left=False):
        sw, sh, wa = screen_and_taskbar()
        x = wa[0] + 8 if left else wa[2] - self.width - 8
        y = wa[3] - self.height - 4
        self.root.geometry(f"+{x}+{y}")
        self._save_pos()

    def snap_taskbar(self):
        self._snap(left=False)

    def snap_taskbar_left(self):
        self._snap(left=True)

    def set_interval(self, ms):
        self.update_ms = ms
        self.cfg["update_ms"] = ms
        save_config(self.cfg)

    def set_alpha(self, a):
        self.root.attributes("-alpha", a)
        self.cfg["alpha"] = a
        save_config(self.cfg)

    def _do_autostart(self):
        toggle_autostart()

    def _show_menu(self, e):
        self.menu.tk_popup(e.x_root, e.y_root)

    def _quit(self):
        self._save_pos()
        try:
            if self._tray is not None:
                self._tray.stop()
        except Exception:
            pass
        self.root.destroy()

    # ---------------- 系统托盘 ----------------
    @staticmethod
    def _tray_icon_image():
        from PIL import Image, ImageDraw
        img = Image.new("RGBA", (64, 64), (22, 27, 34, 255))
        d = ImageDraw.Draw(img)
        d.rectangle([8, 36, 22, 56], fill=(88, 166, 255))    # CPU 蓝
        d.rectangle([25, 20, 39, 56], fill=(63, 185, 80))    # 内存 绿
        d.rectangle([42, 28, 56, 56], fill=(210, 153, 34))   # 磁盘 黄
        d.rectangle([6, 57, 58, 60], fill=(139, 148, 158))
        return img

    def _start_tray(self):
        try:
            import pystray
            from pystray import Menu, MenuItem
        except ImportError:
            return

        # pystray 的 win32 后端在创建托盘窗口后会调用
        # ChangeWindowMessageFilterEx, 在打包 exe / 受限令牌照常场景下
        # 可能抛 WinError 5 (拒绝访问)。该调用只影响 explorer 重启后
        # 重新收到 WM_TASKBARCREATED, 失败可安全忽略。
        try:
            from pystray import _win32 as _p32
            _orig = _p32.win32.ChangeWindowMessageFilterEx

            def _safe(*args, **kwargs):
                try:
                    return _orig(*args, **kwargs)
                except OSError:
                    return None

            _p32.win32.ChangeWindowMessageFilterEx = _safe
        except Exception:
            pass

        menu = Menu(
            MenuItem("显示/隐藏面板",
                     lambda: self._actions.put("toggle"), default=True),
            MenuItem("退出", lambda: self._actions.put("quit")),
        )

        def run():
            for attempt in range(3):
                try:
                    icon = pystray.Icon("SysMon", self._tray_icon_image(),
                                        "SysMon 系统监视", menu)
                    self._tray = icon
                    icon.run()
                    return
                except Exception:
                    time.sleep(1 + attempt)

        threading.Thread(target=run, daemon=True).start()

    def _poll_actions(self):
        """托盘线程通过队列与 Tk 主线程通信"""
        try:
            while True:
                act = self._actions.get_nowait()
                if act == "toggle":
                    self.toggle_panel()
                elif act == "quit":
                    self._quit()
        except queue.Empty:
            pass
        self.root.after(150, self._poll_actions)

    # ---------------- 数据更新 ----------------
    def _update(self):
        try:
            cpu = psutil.cpu_percent(interval=None)
            self.vm = psutil.virtual_memory()
            self.du = psutil.disk_usage(os.environ.get("SystemDrive", "C:") + "\\")

            net = psutil.net_io_counters()
            now = time.time()
            dt = max(now - self.prev_net_t, 1e-6)
            self.rx = (net.bytes_recv - self.prev_net.bytes_recv) / dt
            self.tx = (net.bytes_sent - self.prev_net.bytes_sent) / dt
            self.prev_net, self.prev_net_t = net, now

            rows = self.rows
            rows["cpu"]["val"].config(text=f"{cpu:.0f}%")
            rows["cpu"]["spark"].push(cpu)

            self.gpu_data = self.gpu.sample()
            if self.gpu_data:
                g = self.gpu_data[0]
                txt = f"{g['util']:.0f}%"
                if g["mem_total"] > 0:
                    txt += f"  {g['mem_used']:.1f}/{g['mem_total']:.1f}G"
                if g["temp"] is not None:
                    txt += f"  {g['temp']:.0f}°C"
                rows["gpu"]["val"].config(text=txt, fg=FG)
                rows["gpu"]["spark"].push(g["util"])
            else:
                rows["gpu"]["val"].config(text="N/A", fg=DIM)
                rows["gpu"]["spark"].push(0)

            rows["mem"]["val"].config(text=f"{self.vm.percent:.0f}%")
            rows["mem"]["spark"].push(self.vm.percent)

            rows["disk"]["val"].config(text=f"{self.du.percent:.0f}%")
            rows["disk"]["spark"].push(self.du.percent)

            # 网络按 10MB/s 满格换算百分比
            cap = 10 * 1024 * 1024
            net_pct = max(self.rx, self.tx) / cap * 100
            rows["net"]["val"].config(
                text=f"↓{fmt_speed(self.rx)} ↑{fmt_speed(self.tx)}")
            rows["net"]["spark"].push(net_pct)

            for r in self.rows.values():
                r["spark"].redraw()

            up = int(time.time() - self.boot_time)
            d, rem = divmod(up, 86400)
            h, rem = divmod(rem, 3600)
            m, s = divmod(rem, 60)
            self.status.config(
                text=f"运行 {d}天 {h:02d}:{m:02d}:{s:02d}   "
                     f"CPU {rows['cpu']['val'].cget('text')} | "
                     f"GPU {rows['gpu']['val'].cget('text')} | "
                     f"内存 {self.vm.percent:.0f}% | "
                     f"磁盘 {self.du.percent:.0f}%")
        except Exception as exc:  # 防止单次采样异常导致退出
            msg = str(exc)
            if msg != getattr(self, "_last_err", None):  # 同一错误只打印一次
                import traceback
                traceback.print_exc(file=sys.stderr)
                self._last_err = msg
            self.status.config(text=f"采样异常: {exc}")
        self.root.after(self.update_ms, self._update)


def main():
    if sys.platform != "win32":
        print("本程序依赖 Windows API, 请在 Windows 上运行。")
        sys.exit(1)
    ensure_single_instance()
    app = SysMonApp()
    app.root.mainloop()


if __name__ == "__main__":
    main()
