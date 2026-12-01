# -*- coding: utf-8 -*-
"""
屏幕取字 · ScreenOCR
------------------------------------------------
Ctrl + Alt + Q   框选一块区域 -> 识别数字/字母 -> 自动复制到剪贴板
Ctrl + Alt + W   框选一块区域 -> 持续监控，内容一变就自动刷新剪贴板（再按一次停止）
Ctrl + Alt + X   停止持续监控
右键状态条       更多设置（识别模式 / 退出）

全部离线运行，截图不会离开本机。
"""

import ctypes
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes

import numpy as np
from PIL import Image, ImageGrab

# ---------------------------------------------------------------- 基础配置

FROZEN = getattr(sys, "frozen", False)
if FROZEN:
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")

# 无控制台运行时（pythonw / --windowed），把输出接到空设备，避免 print 崩溃
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.path.join(APP_DIR, "error.log"), "a", encoding="utf-8")

BG = "#14161a"
FG = "#eaeaea"
C_OK = "#3ddc84"
C_BUSY = "#ffcc00"
C_MON = "#4da3ff"
C_ERR = "#ff6b6b"
C_MUTED = "#8b93a1"

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

MOD_MAP = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT,
           "shift": MOD_SHIFT, "win": MOD_WIN}

DEFAULT_CONFIG = {
    "hotkey_once": "ctrl+alt+q",
    "hotkey_monitor": "ctrl+alt+w",
    "hotkey_stop": "ctrl+alt+x",
    "alnum_only": True,          # 只保留 0-9 A-Z a-z
    "monitor_interval": 0.8,     # 持续监控的轮询间隔（秒）
    "upscale": 2,                # 小区域自动放大倍数，提升小字准确率
    "show_toast": True,          # 复制后弹出结果提示
}

# ---------------------------------------------------------------- 进程级设置

def set_dpi_aware():
    """让 Tk 坐标与屏幕物理像素一致，避免高分屏截图错位。"""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


set_dpi_aware()


def virtual_screen():
    """整个虚拟桌面（含多显示器）的原点与尺寸，单位为物理像素。"""
    u32 = ctypes.windll.user32
    return (u32.GetSystemMetrics(76), u32.GetSystemMetrics(77),
            u32.GetSystemMetrics(78), u32.GetSystemMetrics(79))


def cursor_pos():
    pt = wintypes.POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def pad_bbox(bbox, pad=8):
    """向外扩几个像素：用户框得紧时，边缘字符容易被切掉半个。"""
    vx, vy, vw, vh = virtual_screen()
    left, top, right, bottom = bbox
    return (max(vx, left - pad), max(vy, top - pad),
            min(vx + vw, right + pad), min(vy + vh, bottom + pad))


# ---------------------------------------------------------------- 剪贴板

_k32 = ctypes.windll.kernel32
_u32 = ctypes.windll.user32
_k32.GlobalAlloc.restype = ctypes.c_void_p
_k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_k32.GlobalLock.restype = ctypes.c_void_p
_k32.GlobalLock.argtypes = [ctypes.c_void_p]
_k32.GlobalUnlock.argtypes = [ctypes.c_void_p]
_u32.SetClipboardData.restype = wintypes.HANDLE
_u32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]


def set_clipboard(text):
    """写入系统剪贴板（Win32 原生实现，脚本活着就一直有效）。"""
    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    for _ in range(12):
        if _u32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return False
    try:
        _u32.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\x00\x00"
        handle = _k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        ptr = _k32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        _k32.GlobalUnlock(handle)
        if not _u32.SetClipboardData(CF_UNICODETEXT, handle):
            return False
        return True
    finally:
        _u32.CloseClipboard()


# ---------------------------------------------------------------- 配置

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    except Exception:
        pass
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def parse_hotkey(text):
    mods, vk = 0, None
    for part in str(text).lower().split("+"):
        part = part.strip()
        if not part:
            continue
        if part in MOD_MAP:
            mods |= MOD_MAP[part]
        elif len(part) == 1:
            vk = ord(part.upper())
        elif re.fullmatch(r"f([1-9]|1[0-2])", part):
            vk = 0x70 + int(part[1:]) - 1
    return mods, vk


# ---------------------------------------------------------------- OCR 引擎

class Ocr:
    def __init__(self):
        self.engine = None
        self.kind = None
        self.error = None
        self.lock = threading.Lock()

    def load(self):
        try:
            from rapidocr_onnxruntime import RapidOCR as V1
            self.engine = V1()
            self.kind = "v1"
            return True
        except Exception as e1:
            try:
                from rapidocr import RapidOCR as V3
                self.engine = V3()
                self.kind = "v3"
                return True
            except Exception as e2:
                self.error = f"{e1} | {e2}"
                return False

    def _prep(self, img, upscale):
        w, h = img.size
        if upscale and (w < 520 or h < 140):
            img = img.resize((int(w * upscale), int(h * upscale)), Image.LANCZOS)
        arr = np.array(img.convert("RGB"))[:, :, ::-1]          # RGB -> BGR
        return np.ascontiguousarray(arr)

    def read(self, img, upscale=2):
        """返回 [(四点坐标, 文本, 置信度), ...]"""
        if self.engine is None:
            return []
        arr = self._prep(img, upscale)
        with self.lock:
            try:
                if self.kind == "v1":
                    result, _ = self.engine(arr)
                    items = []
                    for row in (result or []):
                        box, text, score = row[0], row[1], row[2]
                        if text and str(text).strip():
                            items.append((box, str(text), float(score)))
                    return items
                out = self.engine(arr)
                items = []
                boxes = getattr(out, "boxes", None)
                txts = getattr(out, "txts", None)
                scores = getattr(out, "scores", None)
                if boxes is not None and txts is not None:
                    for i, t in enumerate(txts):
                        if t and str(t).strip():
                            sc = float(scores[i]) if scores is not None else 1.0
                            items.append((boxes[i], str(t), sc))
                return items
            except Exception:
                return []


OCR = Ocr()


def assemble(items, alnum_only=True):
    """把 OCR 结果按行聚合，拼成文本。"""
    if not items:
        return "", ""
    heights = []
    for box, _, _ in items:
        ys = [p[1] for p in box]
        heights.append(max(ys) - min(ys))
    heights.sort()
    med_h = heights[len(heights) // 2] if heights else 20
    thr = max(8.0, med_h * 0.6)

    rows = []
    for box, text, _score in items:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cy, cx = sum(ys) / len(ys), sum(xs) / len(xs)
        left, right = min(xs), max(xs)
        for row in rows:
            if abs(cy - row["cy"]) <= thr:
                row["items"].append((cx, text, left, right))
                row["cy"] = (row["cy"] * row["n"] + cy) / (row["n"] + 1)
                row["n"] += 1
                break
        else:
            rows.append({"cy": cy, "n": 1, "items": [(cx, text, left, right)]})

    rows.sort(key=lambda r: r["cy"])
    lines = []
    for row in rows:
        parts = sorted(row["items"], key=lambda x: x[0])
        buf = []
        prev_right = None
        for _cx, text, left, right in parts:
            # 词块之间留出明显间隙时补一个空格，保持原始排版
            if prev_right is not None and left - prev_right > med_h * 0.35:
                buf.append(" ")
            buf.append(text)
            prev_right = right if prev_right is None else max(prev_right, right)
        lines.append("".join(buf))
    raw = "\n".join(lines)

    if not alnum_only:
        return raw, raw

    cleaned = []
    for ln in lines:
        s = re.sub(r"[^0-9A-Za-z]", "", ln)
        if s:
            cleaned.append(s)
    return ("\n".join(cleaned) if cleaned else raw), raw


# ---------------------------------------------------------------- 区域框选

class RegionSelector:
    """全屏变暗遮罩，拖拽鼠标框选。"""

    def __init__(self, root, on_done, on_cancel=None):
        self.on_done = on_done
        self.on_cancel = on_cancel
        self.start = None
        self.rect_id = None
        vx, vy, vw, vh = virtual_screen()
        self.vx, self.vy = vx, vy

        top = tk.Toplevel(root)
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.attributes("-alpha", 0.38)
        top.configure(bg="black")
        top.geometry(f"{vw}x{vh}{vx:+d}{vy:+d}")

        canvas = tk.Canvas(top, bg="black", highlightthickness=0, cursor="crosshair")
        canvas.pack(fill="both", expand=True)
        canvas.create_text(vw // 2, 46,
                           text="拖动鼠标框选识别区域    ·    Esc 取消",
                           fill="white", font=("Microsoft YaHei UI", 17, "bold"))
        canvas.create_text(vw // 2, 82,
                           text="松手即自动识别并复制到剪贴板",
                           fill="#ffffff", font=("Microsoft YaHei UI", 12))

        canvas.bind("<ButtonPress-1>", self._press)
        canvas.bind("<B1-Motion>", self._move)
        canvas.bind("<ButtonRelease-1>", self._release)
        top.bind("<Escape>", lambda e: self._cancel())
        top.focus_force()

        self.top, self.canvas = top, canvas

    def _press(self, e):
        self.start = (e.x, e.y)
        if self.rect_id:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(
            e.x, e.y, e.x, e.y, outline="#ff4d4f", width=2, fill="#ff4d4f", stipple="gray12")

    def _move(self, e):
        if not self.start or not self.rect_id:
            return
        self.canvas.coords(self.rect_id, self.start[0], self.start[1], e.x, e.y)

    def _release(self, e):
        if not self.start:
            return self._cancel()
        x1, y1 = self.start
        x2, y2 = e.x, e.y
        left, right = sorted((x1, x2))
        top_, bottom = sorted((y1, y2))
        self._close()
        if right - left < 6 or bottom - top_ < 6:
            if self.on_cancel:
                self.on_cancel()
            return
        self.on_done((left + self.vx, top_ + self.vy, right + self.vx, bottom + self.vy))

    def _close(self):
        try:
            # 先把蒙层透明化再销毁，屏幕立刻恢复，避免截到残影
            self.top.attributes("-alpha", 0.0)
            self.top.update_idletasks()
            self.top.destroy()
        except Exception:
            pass

    def _cancel(self):
        self._close()
        if self.on_cancel:
            self.on_cancel()


# ---------------------------------------------------------------- 主程序

class App:
    def __init__(self):
        self.cfg = load_config()
        if not os.path.exists(CONFIG_PATH):
            save_config(self.cfg)          # 首次运行生成可编辑的配置文件
        self.q = queue.Queue()
        self.selector = None
        self.monitor_stop = None
        self.monitor_thread = None
        self.monitor_bbox = None
        self.busy = False
        self.toast_win = None
        self.toast_job = None
        self.ready = False

        self.root = tk.Tk()
        self.root.title("屏幕取字")
        self._build_bar()

        self.root.after(50, self._pump)
        threading.Thread(target=self._boot, daemon=True).start()
        threading.Thread(target=self._hotkey_loop, daemon=True).start()

    # ---------------- 状态条 ----------------

    def _build_bar(self):
        r = self.root
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.attributes("-alpha", 0.95)
        r.configure(bg=BG)

        w, h = 424, 50
        vx, vy, vw, vh = virtual_screen()
        x = vx + vw - w - 26
        y = vy + vh - h - 90
        r.geometry(f"{w}x{h}+{x}+{y}")

        self.dot = tk.Label(r, text="●", fg=C_BUSY, bg=BG, font=("Segoe UI", 13))
        self.dot.place(x=14, y=14)
        self.lbl = tk.Label(r, text="正在加载识别引擎…", fg=FG, bg=BG,
                            font=("Microsoft YaHei UI", 10), anchor="w")
        self.lbl.place(x=36, y=15, width=w - 52)

        for widget in (r, self.dot, self.lbl):
            widget.bind("<ButtonPress-1>", self._drag_start)
            widget.bind("<B1-Motion>", self._drag_move)
            widget.bind("<Double-Button-1>", lambda e: self.start_select("once"))
            widget.bind("<Button-3>", self._popup)

        self.menu = tk.Menu(r, tearoff=0, bg="#ffffff", fg="#222",
                            activebackground="#e8f0fe", font=("Microsoft YaHei UI", 9))
        self.menu.add_command(label="框选识别一次   Ctrl+Alt+Q", command=lambda: self.start_select("once"))
        self.menu.add_command(label="框选并持续监控   Ctrl+Alt+W", command=lambda: self.start_select("monitor"))
        self.menu.add_command(label="停止监控   Ctrl+Alt+X", command=self.stop_monitor)
        self.menu.add_separator()
        self.menu.add_command(label="切换识别模式（当前：数字字母）", command=self.toggle_mode)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=self.quit)

    def _drag_start(self, e):
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _popup(self, e):
        self.menu.tk_popup(e.x_root, e.y_root)

    def set_status(self, color, text):
        self.dot.configure(fg=color)
        self.lbl.configure(text=text)

    # ---------------- 后台启动 ----------------

    def _boot(self):
        ok = OCR.load()
        self.q.put(("ready", ok))

    def _hotkey_loop(self):
        u32 = ctypes.windll.user32
        u32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        u32.RegisterHotKey.restype = wintypes.BOOL
        mapping = [("once", self.cfg["hotkey_once"]),
                   ("monitor", self.cfg["hotkey_monitor"]),
                   ("stop", self.cfg["hotkey_stop"])]
        failed = []
        hid = 1
        for name, combo in mapping:
            mods, vk = parse_hotkey(combo)
            if vk is None or not u32.RegisterHotKey(None, hid, mods | MOD_NOREPEAT, vk):
                failed.append(combo)
            hid += 1
        self.q.put(("hotkeys", failed))

        msg = wintypes.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY:
                self.q.put(("hotkey", int(msg.wParam)))

    def _pump(self):
        try:
            while True:
                kind, *payload = self.q.get_nowait()
                if kind == "ready":
                    self._on_ready(payload[0])
                elif kind == "hotkeys":
                    self._on_hotkeys(payload[0])
                elif kind == "hotkey":
                    self._on_hotkey(payload[0])
                elif kind == "status":
                    self.set_status(*payload)
                elif kind == "result":
                    self._on_result(*payload)
                elif kind == "error":
                    self._on_error(payload[0])
        except queue.Empty:
            pass
        self.root.after(40, self._pump)

    def _on_ready(self, ok):
        self.ready = ok
        if ok:
            self.set_status(C_OK, "就绪   Ctrl+Alt+Q 框选识别")
        else:
            self.set_status(C_ERR, "识别引擎加载失败，请查看控制台")
            print("OCR 加载失败：", OCR.error, file=sys.stderr)

    def _on_hotkeys(self, failed):
        if failed:
            self.set_status(C_ERR, "热键被占用：" + "、".join(failed))

    def _on_hotkey(self, hid):
        if hid == 1:
            self.start_select("once")
        elif hid == 2:
            self.start_select("monitor")
        elif hid == 3:
            self.stop_monitor()

    # ---------------- 框选 ----------------

    def start_select(self, mode):
        if not self.ready:
            self.set_status(C_ERR, "识别引擎还没就绪…")
            return
        if self.selector is not None:
            return
        self.stop_monitor(silent=True)
        self._hide_toast()

        def done(bbox):
            self.selector = None
            if mode == "once":
                self.set_status(C_BUSY, "识别中…")
                threading.Thread(target=self._job_once, args=(bbox,), daemon=True).start()
            else:
                self.start_monitor(bbox)

        def cancel():
            self.selector = None
            self.set_status(C_OK, "就绪   Ctrl+Alt+Q 框选识别")

        self.root.attributes("-topmost", False)
        self.selector = RegionSelector(self.root, done, cancel)

    # ---------------- 单次识别 ----------------

    def _grab(self, bbox):
        return ImageGrab.grab(bbox=bbox, all_screens=True)

    def _job_once(self, bbox):
        try:
            time.sleep(0.2)                       # 等遮罩消失，抓到干净画面
            img = self._grab(pad_bbox(bbox))
            items = OCR.read(img, self.cfg.get("upscale", 2))
            text, _raw = assemble(items, self.cfg.get("alnum_only", True))
            if not text:
                self.q.put(("error", "没识别到内容，试着把框拉大一点"))
                return
            if set_clipboard(text):
                self.q.put(("result", text, bbox))
            else:
                self.q.put(("error", "剪贴板被其它程序占用"))
        except Exception as e:
            self.q.put(("error", f"识别失败：{e}"))

    def _on_result(self, text, bbox):
        self.set_status(C_OK, "已复制   Ctrl+Alt+Q 框选识别")
        if self.cfg.get("show_toast", True):
            self.show_toast(text, bbox)
        else:
            pass

    def _on_error(self, msg):
        self.set_status(C_ERR, msg)
        self.root.after(2200, lambda: self.set_status(
            C_MON if self.monitor_thread else C_OK,
            "监控中   Ctrl+Alt+X 停止" if self.monitor_thread else "就绪   Ctrl+Alt+Q 框选识别"))

    # ---------------- 持续监控 ----------------

    def start_monitor(self, bbox):
        self.stop_monitor(silent=True)
        self.monitor_bbox = bbox
        self.monitor_stop = threading.Event()
        self.set_status(C_MON, "监控中   Ctrl+Alt+X 停止")
        self.monitor_thread = threading.Thread(
            target=self._monitor_loop, args=(bbox, self.monitor_stop), daemon=True)
        self.monitor_thread.start()

    def _monitor_loop(self, bbox, stop):
        interval = float(self.cfg.get("monitor_interval", 0.8))
        last = None
        misses = 0
        while not stop.is_set():
            try:
                img = self._grab(pad_bbox(bbox))
                items = OCR.read(img, self.cfg.get("upscale", 2))
                text, _ = assemble(items, self.cfg.get("alnum_only", True))
                if text and text != last:
                    if set_clipboard(text):
                        last = text
                        misses = 0
                        self.q.put(("result", text, bbox))
                elif not text:
                    misses += 1
            except Exception:
                misses += 1
            if misses > 30:
                self.q.put(("error", "监控区域长时间无内容，已暂停"))
                break
            stop.wait(interval)

    def stop_monitor(self, silent=False):
        if self.monitor_stop is not None:
            self.monitor_stop.set()
        self.monitor_stop = None
        self.monitor_thread = None
        if not silent:
            self.set_status(C_OK, "就绪   Ctrl+Alt+Q 框选识别")

    # ---------------- 结果提示 ----------------

    def _hide_toast(self):
        if self.toast_job:
            try:
                self.root.after_cancel(self.toast_job)
            except Exception:
                pass
            self.toast_job = None
        if self.toast_win is not None:
            try:
                self.toast_win.destroy()
            except Exception:
                pass
            self.toast_win = None

    def show_toast(self, text, bbox=None):
        self._hide_toast()
        preview = text if len(text) <= 120 else text[:120] + "…"

        win = tk.Toplevel(self.root)
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#1d2026")

        title = tk.Label(win, text="已复制到剪贴板", fg=C_OK, bg="#1d2026",
                         font=("Microsoft YaHei UI", 8), justify="left", anchor="w")
        body = tk.Label(win, text=preview, fg="#ffffff", bg="#1d2026", justify="left",
                        anchor="nw", wraplength=480, font=("Consolas", 12))
        title.place(x=12, y=8)
        body.place(x=12, y=28)
        win.update_idletasks()

        # 用字体实测尺寸，避免按字符数估算导致文字被截断
        w = min(520, max(170, max(body.winfo_reqwidth(), title.winfo_reqwidth()) + 24))
        h = 28 + body.winfo_reqheight() + 12

        cx, cy = cursor_pos()
        vx, vy, vw, vh = virtual_screen()
        x = min(max(vx + 8, cx + 16), vx + vw - w - 8)
        y = min(max(vy + 8, cy + 22), vy + vh - h - 8)
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.deiconify()

        self.toast_win = win
        self.toast_job = self.root.after(2400, self._hide_toast)

    # ---------------- 其它 ----------------

    def toggle_mode(self):
        self.cfg["alnum_only"] = not self.cfg.get("alnum_only", True)
        save_config(self.cfg)
        label = "数字字母" if self.cfg["alnum_only"] else "原样保留"
        self.menu.entryconfigure(4, label=f"切换识别模式（当前：{label}）")
        self.set_status(C_OK, f"识别模式：{label}")

    def quit(self):
        self.stop_monitor(silent=True)
        save_config(self.cfg)
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
