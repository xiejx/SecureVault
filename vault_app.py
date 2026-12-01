"""便携加密保险箱 —— 图形界面（tkinter）。

特点：
* 免安装、双击即用：程序与保险箱数据放在同一目录，整个文件夹可直接搬上 U 盘
* 支持把文件 / 整个文件夹从资源管理器拖进窗口，目录层级会被完整保留
* 支持新建文件夹、重命名、移动到其他文件夹、递归删除
* 双击文件即可像资源管理器那样用系统默认程序打开，改动会在锁定/退出时自动回存
* 右键或工具栏「导出」可把文件按原目录结构解密还原到本地
* 空闲自动锁定，锁定后内存中的密钥被丢弃
* 深色 / 浅色 / 跟随系统三态主题，深色为默认
* 主题等偏好保存在程序目录的便携 settings.json 中，不写注册表
"""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk

try:  # 跟随系统主题需要读取注册表，非 Windows 平台直接回退深色
    import winreg
except ImportError:  # pragma: no cover
    winreg = None

from vault_store import (
    DEFAULT_AUTO_LOCK,
    Vault,
    VaultError,
    ancestors_of,
    name_of,
    parent_of,
)

# ---- 拖拽支持（tkinterdnd2 可选，缺失时退化为按钮添加）----
DND_AVAILABLE = True
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except Exception:  # pragma: no cover
    DND_AVAILABLE = False
    DND_FILES = None
    TkinterDnD = None

try:  # 抗锯齿圆角绘制；缺失时回退为 Canvas 多边形近似
    from PIL import Image, ImageDraw, ImageTk
    PIL_AVAILABLE = True
except Exception:  # pragma: no cover
    Image = ImageDraw = ImageTk = None
    PIL_AVAILABLE = False

FOLDER_PREFIX = "folder:"
FILE_PREFIX = "file:"
ROOT_LABEL = "（根目录）"
APP_NAME = "便携加密保险箱"
APP_VERSION = "v1.0.1"
THEME_MODES = (("light", "浅色"), ("dark", "深色"), ("auto", "跟随系统"))


def _mix(color_a: str, color_b: str, ratio: float) -> str:
    """把颜色 a 按 ratio 混向 b（0 为纯 a，1 为纯 b）。"""
    a = color_a.lstrip("#")
    b = color_b.lstrip("#")
    ra, ga, ba = int(a[0:2], 16), int(a[2:4], 16), int(a[4:6], 16)
    rb, gb, bb = int(b[0:2], 16), int(b[2:4], 16), int(b[4:6], 16)
    r = round(ra + (rb - ra) * ratio)
    g = round(ga + (gb - ga) * ratio)
    bl = round(ba + (bb - ba) * ratio)
    return f"#{r:02x}{g:02x}{bl:02x}"


def _rounded_points(x0: float, y0: float, x1: float, y1: float,
                    radius: float, steps: int = 10) -> list[float]:
    """采样圆角矩形轮廓，供无 Pillow 时用 Canvas 多边形近似。"""
    r = max(0.0, min(radius, (x1 - x0) / 2, (y1 - y0) / 2))
    points: list[float] = []
    corners = (
        (x1 - r, y0 + r, 270.0),
        (x1 - r, y1 - r, 0.0),
        (x0 + r, y1 - r, 90.0),
        (x0 + r, y0 + r, 180.0),
    )
    for cx, cy, start in corners:
        for i in range(steps + 1):
            angle = math.radians(start + 90.0 * i / steps)
            points.extend((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return points


def _rounded_photo(width: int, height: int, radius: float, fill: str,
                   outline: str = "", border: int = 1):
    """用 Pillow 超采样生成抗锯齿圆角矩形位图；不可用时返回 None。"""
    if not PIL_AVAILABLE or width < 1 or height < 1:
        return None
    radius = max(0.0, min(radius, width / 2, height / 2))
    scale = 4
    image = Image.new("RGBA", (width * scale, height * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, width * scale - 1, height * scale - 1),
        radius=radius * scale, fill=fill,
        outline=outline or None, width=max(1, border * scale),
    )
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
    return ImageTk.PhotoImage(image.resize((width, height), resample))


def _paint_rounded(canvas: tk.Canvas, tag: str, width: int, height: int,
                   radius: float, fill: str, outline: str = "",
                   border: int = 1, x0: int = 0, y0: int = 0) -> None:
    """在 Canvas 上铺一层圆角背景（Pillow 优先，缺失时退化）。"""
    canvas.delete(tag)
    width, height = max(1, int(width)), max(1, int(height))
    photos = getattr(canvas, "_round_photos", None)
    if photos is None:
        photos = {}
        canvas._round_photos = photos
    photo = _rounded_photo(width, height, radius, fill, outline, border)
    if photo is not None:
        photos[tag] = photo
        canvas.create_image(x0, y0, anchor="nw", image=photo, tags=(tag,))
    else:
        points = _rounded_points(
            x0 + 0.5, y0 + 0.5, x0 + width - 0.5, y0 + height - 0.5, radius
        )
        canvas.create_polygon(
            points, fill=fill, outline=outline or fill,
            width=max(1, border), tags=(tag,),
        )
    canvas.tag_lower(tag)


def _outline_rounded(canvas: tk.Canvas, tag: str, width: int, height: int,
                     radius: float, color: str) -> None:
    """只画圆角描边（键盘焦点环等）。"""
    points = _rounded_points(
        0.5, 0.5, max(1, width) - 0.5, max(1, height) - 0.5, radius
    )
    canvas.create_polygon(points, fill="", outline=color, width=1, tags=(tag,))


THEMES = {
    "dark": {
        "mode": "dark",
        "bg": "#05080a",
        "surface": "#0b0f12",
        "surface2": "#0f151a",
        "panel": "#11171c",
        "panel_hi": "#151c22",
        "line": "#1d2328",
        "line_strong": "#2f373e",
        "text": "#e9eef2",
        "text_dim": "#a3adb6",
        "muted": "#6b7680",
        "accent": "#b3c3d1",
        "accent_hi": "#e6eff6",
        "accent_dk": "#5d7182",
        "danger": "#b85f4d",
        "input_bg": "#070a0b",
        "select_bg": "#1b242b",
        "chip_bg": "#161e24",
        "folder": "#b3c3d1",
        "file": "#8d9aa5",
        "knob": "#cbd8e2",
        "knob_hi": "#eef5fa",
        "knob_text": "#0f1c26",
        "seg_bg": "#b3c3d1",
        "seg_fg": "#0c1620",
        "mark_bg": "#b3c3d1",
        "mark_fg": "#0d1a24",
    },
    "light": {
        "mode": "light",
        "bg": "#e9edf1",
        "surface": "#f8fafc",
        "surface2": "#f0f4f7",
        "panel": "#eef2f5",
        "panel_hi": "#e6ecf1",
        "line": "#dadfe2",
        "line_strong": "#c5cbd0",
        "text": "#121c24",
        "text_dim": "#475764",
        "muted": "#7b8a94",
        "accent": "#4a6072",
        "accent_hi": "#24394a",
        "accent_dk": "#8ea2b2",
        "danger": "#a94b39",
        "input_bg": "#ffffff",
        "select_bg": "#dde7ee",
        "chip_bg": "#e8eff4",
        "folder": "#6f92a9",
        "file": "#5f717e",
        "knob": "#cbd8e2",
        "knob_hi": "#eef5fa",
        "knob_text": "#0f1c26",
        "seg_bg": "#24394a",
        "seg_fg": "#eef5fa",
        "mark_bg": "#3f586a",
        "mark_fg": "#f2f8fc",
    },
}

# 圆盘锁的密码面板：深色主题用近黑金属，浅色主题换成石墨灰（旋钮保持金属色）
DIAL_PANELS = {
    "dark": {
        "panel": "#11171c",
        "panel_line": "#26313a",
        "input": "#070a0b",
        "input_line": "#2f373e",
        "focus": "#b3c3d1",
        "text": "#e9eef2",
        "muted": "#8a97a1",
        "knob": "#cbd8e2",
        "knob_hi": "#eef5fa",
        "knob_text": "#0f1c26",
    },
    "light": {
        "panel": "#232b31",
        "panel_line": "#39434b",
        "input": "#141a1f",
        "input_line": "#3c464e",
        "focus": "#b3c3d1",
        "text": "#e9eef2",
        "muted": "#98a4ad",
        "knob": "#cbd8e2",
        "knob_hi": "#eef5fa",
        "knob_text": "#0f1c26",
    },
}

# 刻度环盘面：深色主题保持深色金属，浅色主题换成浅灰钢材
DIAL_PLATES = {
    "dark": {
        "plate": "#0f151a",
        "plate_line": "#2f373e",
        "ring": "#1d2328",
        "tick": "#b3c3d1",
        "tick_dim": "#5d7182",
        "bolt": "#5d7182",
        "sheen": "#eef5fa",
    },
    "light": {
        "plate": "#e6ebef",
        "plate_line": "#c7d1d9",
        "ring": "#d2dae1",
        "tick": "#7c8e9c",
        "tick_dim": "#a9b7c1",
        "bolt": "#8195a4",
        "sheen": "#24394a",
    },
}


def format_mtime(value: str) -> str:
    """把 ISO 时间串压缩成「2026-11-28 14:03」样式。"""
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return value


def detect_system_theme() -> str:
    """读取 Windows 应用主题偏好；其他平台默认深色。"""
    if sys.platform == "win32" and winreg is not None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if value else "dark"
        except Exception:
            pass
    return "dark"


def animations_enabled() -> bool:
    """遵循系统「显示动画」偏好；Windows 下读取 SPI_GETCLIENTAREAANIMATION。"""
    if sys.platform == "win32":
        try:
            value = ctypes.c_int(1)
            ok = ctypes.windll.user32.SystemParametersInfoW(
                0x1042, 0, ctypes.byref(value), 0
            )
            if ok:
                return bool(value.value)
        except Exception:
            pass
    return True


def app_dir() -> Path:
    """程序所在目录：打包后为 exe 所在目录，开发时为源码目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


VAULT_DIR = app_dir() / "vault"
WORKSPACE_DIR = app_dir() / ".vault_open"   # 双击打开时的临时解密目录
SETTINGS_PATH = app_dir() / "settings.json"  # 便携设置文件，跟随程序目录
DEFAULT_SETTINGS = {"theme": "dark"}
THEME_MODE_KEYS = {mode for mode, _ in THEME_MODES}


def human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def unique_target(target: Path) -> Path:
    """导出时避免覆盖同名文件。"""
    if not target.exists():
        return target
    stem, suffix = target.stem, target.suffix
    i = 1
    while True:
        candidate = target.with_name(f"{stem} ({i}){suffix}")
        if not candidate.exists():
            return candidate
        i += 1


def make_folder_icon(size: int, color: str, bg: str) -> tk.PhotoImage:
    """绘制文件夹图标，颜色跟随主题；背景透明。"""
    img = tk.PhotoImage(width=size, height=size)
    scale = size / 16.0

    def rect(x0: int, y0: int, x1: int, y1: int, fill: str) -> None:
        px0, py0 = int(round(x0 * scale)), int(round(y0 * scale))
        px1, py1 = int(round((x1 + 1) * scale)), int(round((y1 + 1) * scale))
        img.put(fill, to=(px0, py0, max(px0 + 1, px1), max(py0 + 1, py1)))

    edge = _mix(color, "#000000", 0.38)
    rect(1, 3, 5, 4, edge)          # 标签页
    rect(2, 3, 5, 3, color)
    rect(1, 4, 14, 13, edge)        # 主体轮廓
    rect(2, 5, 13, 12, color)       # 主体填充
    rect(2, 5, 13, 6, _mix(color, "#ffffff", 0.18))
    return img


def make_file_icon(size: int, color: str, bg: str) -> tk.PhotoImage:
    """绘制文件图标：细描边纸张 + 文本行，颜色跟随主题。"""
    img = tk.PhotoImage(width=size, height=size)
    scale = size / 16.0

    def rect(x0: int, y0: int, x1: int, y1: int, fill: str) -> None:
        px0, py0 = int(round(x0 * scale)), int(round(y0 * scale))
        px1, py1 = int(round((x1 + 1) * scale)), int(round((y1 + 1) * scale))
        img.put(fill, to=(px0, py0, max(px0 + 1, px1), max(py0 + 1, py1)))

    rect(3, 1, 11, 14, color)       # 纸张轮廓
    rect(4, 2, 10, 13, bg)          # 挖空
    rect(8, 1, 10, 1, bg)           # 右上折角
    rect(9, 2, 10, 2, bg)
    rect(10, 3, 10, 3, bg)
    line = _mix(color, bg, 0.45)
    for y in (5, 7, 9):
        rect(5, y, 9, y, line)
    rect(5, 11, 7, 11, line)
    return img


def enable_high_dpi() -> None:
    """声明进程 DPI 感知，避免 Windows 对窗口内容做位图拉伸导致界面发虚。

    必须在创建 Tk 窗口之前调用。逐级降级：Win10 1703+ 的 PMv2 → Win8.1 的
    shcore → Vista 的 SetProcessDPIAware。
    """
    if sys.platform != "win32":
        return
    try:  # Windows 10 1703+：按显示器 DPI 感知（V2），最清晰
        fn = ctypes.windll.user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = ctypes.c_bool
        if fn(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:  # Windows 8.1+
        fn = ctypes.windll.shcore.SetProcessDpiAwareness
        fn.argtypes = [ctypes.c_int]
        fn.restype = ctypes.c_long
        if fn(2) == 0:
            return
    except Exception:
        pass
    try:  # Windows Vista+
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class SlimScrollbar(tk.Canvas):
    """极简滚动条：只画一条细滑块，无箭头、无边框。"""

    def __init__(self, master, app: "VaultApp", command):
        super().__init__(
            master, width=app.px(6), bd=0, highlightthickness=0,
            bg=app.theme["surface"],
        )
        self.app = app
        self.command = command
        self._first = 0.0
        self._last = 1.0
        self._grab = 0.0
        self._dragging = False
        self.bind("<Configure>", lambda _e: self.redraw())
        self.bind("<Button-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        app.themed.append(self)
        self.redraw()

    def set(self, first, last) -> None:
        try:
            self._first, self._last = float(first), float(last)
        except (TypeError, ValueError):
            return
        self.redraw()

    def apply_theme(self, t: dict) -> None:
        self.configure(bg=t["surface"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        h = self.winfo_height()
        if h <= 1 or (self._last - self._first) >= 0.999:
            return
        t = self.app.theme
        w = max(4, self.app.px(6))
        y0 = int(h * self._first) + 2
        y1 = max(y0 + 14, int(h * self._last) - 2)
        thickness = max(3, w - 2)
        color = t["accent_dk"] if self._dragging else t["line_strong"]
        if y1 - y0 <= thickness:
            cy = (y0 + y1) / 2
            self.create_oval(
                w / 2 - thickness / 2, cy - thickness / 2,
                w / 2 + thickness / 2, cy + thickness / 2,
                fill=color, outline="",
            )
        else:
            self.create_line(
                w / 2, y0, w / 2, y1,
                fill=color, width=thickness, capstyle="round",
            )

    def _on_press(self, event) -> None:
        h = max(1, self.winfo_height())
        frac = event.y / h
        if self._first <= frac <= self._last:
            self._grab = frac - self._first
        else:
            span = self._last - self._first
            self._grab = span / 2
            self.command("moveto", f"{max(0.0, min(1.0, frac - self._grab)):.4f}")
        self._dragging = True
        self.redraw()

    def _on_drag(self, event) -> None:
        h = max(1, self.winfo_height())
        frac = max(0.0, min(1.0, event.y / h - self._grab))
        self.command("moveto", f"{frac:.4f}")

    def _on_release(self, _event) -> None:
        self._dragging = False
        self.redraw()


class ThemeSwitch(tk.Canvas):
    """三段式主题切换：圆角胶囊底 + 选中药丸。"""

    def __init__(self, master, app: "VaultApp", show_label: bool = True):
        self.app = app
        self._font = app.f_small
        self._caption_font = app.f_tiny
        self._pad = app.px(3)
        self._seg_pad = app.px(9)
        self._caption = "主题" if show_label else ""
        line = self._font.metrics("linespace")
        self._height = line + app.px(10)
        self._caption_w = (
            self._caption_font.measure(self._caption) + app.px(14) if show_label else 0
        )
        self._segments: list[tuple[str, str, int, int]] = []
        x = self._pad + self._caption_w
        for mode, text in THEME_MODES:
            seg_w = self._font.measure(text) + self._seg_pad * 2
            self._segments.append((mode, text, x, x + seg_w))
            x += seg_w
        self._width = x + self._pad
        super().__init__(
            master, width=self._width, height=self._height,
            bd=0, highlightthickness=0, bg=app.theme["surface"], cursor="hand2",
        )
        self._theme = app.theme
        self._hover = ""
        self.bind("<Button-1>", self._on_click)
        self.bind("<Motion>", self._on_motion)
        self.bind("<Leave>", lambda _e: self._set_hover(""))
        app.themed.append(self)
        self.apply_theme(app.theme)

    def _segment_at(self, x: int) -> str:
        for mode, _text, x0, x1 in self._segments:
            if x0 <= x < x1:
                return mode
        return ""

    def _on_click(self, event) -> None:
        mode = self._segment_at(event.x)
        if mode:
            self.app.set_theme_mode(mode)

    def _on_motion(self, event) -> None:
        self._set_hover(self._segment_at(event.x))

    def _set_hover(self, mode: str) -> None:
        if mode != self._hover:
            self._hover = mode
            self.redraw()

    def apply_theme(self, t: dict) -> None:
        self._theme = t
        self.configure(bg=t["surface"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        t = self._theme
        w, h = self._width, self._height
        _paint_rounded(self, "shell", w, h, h / 2, t["surface"], t["line"], 1)
        if self._caption:
            self.create_text(
                self._pad + self._caption_w / 2 - self.app.px(2), h / 2,
                text=self._caption, fill=t["muted"], font=self._caption_font,
            )
        seg_h = h - self._pad * 2
        active_tag = ""
        for mode, _text, x0, x1 in self._segments:
            if mode == self.app.theme_mode:
                active_tag = f"seg:{mode}"
                _paint_rounded(
                    self, active_tag, x1 - x0, seg_h, seg_h / 2,
                    t["seg_bg"], "", 1, x0=x0, y0=self._pad,
                )
        if active_tag:
            # _paint_rounded 会把底板压到最底层，这里把选中药丸提到外壳之上
            self.tag_raise(active_tag)
        for mode, text, x0, x1 in self._segments:
            if mode == self.app.theme_mode:
                fg = t["seg_fg"]
            elif mode == self._hover:
                fg = t["text_dim"]
            else:
                fg = t["muted"]
            self.create_text(
                (x0 + x1) / 2, h / 2, text=text, fill=fg, font=self._font,
            )


class TextButton(tk.Canvas):
    """扁平文字按钮：Canvas 自绘抗锯齿圆角与悬停配色。"""

    def __init__(self, master, app: "VaultApp", text: str, command, kind: str = "normal"):
        self.app = app
        self.command = command
        self.kind = kind
        self._text = text
        self._font = app.f_sans
        self._padx = app.px(14)
        self._pady = app.px(7)
        self._width = self._font.measure(text) + self._padx * 2
        self._height = self._font.metrics("linespace") + self._pady * 2
        super().__init__(
            master, width=self._width, height=self._height,
            bd=0, highlightthickness=0, takefocus=1, cursor="hand2",
            bg=app.theme["surface"],
        )
        self._enabled = True
        self._hover = False
        self._pressed = False
        self._focused = False
        self._theme = app.theme
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<Return>", self._on_key)
        self.bind("<space>", self._on_key)
        self.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self.bind("<FocusOut>", lambda _e: self._set_focus(False))
        app.themed.append(self)
        self.apply_theme(app.theme)

    def _on_press(self, _event) -> None:
        if self._enabled:
            self._pressed = True
            self.redraw()

    def _on_release(self, event) -> None:
        if not self._pressed:
            return
        self._pressed = False
        inside = 0 <= event.x <= self._width and 0 <= event.y <= self._height
        self.redraw()
        if inside and self._enabled:
            self.command()

    def _on_key(self, _event) -> str:
        if self._enabled:
            self.command()
        return "break"

    def _set_hover(self, hover: bool) -> None:
        if hover != self._hover:
            self._hover = hover
            if not hover:
                self._pressed = False
            self.redraw()

    def _set_focus(self, focused: bool) -> None:
        self._focused = focused
        self.redraw()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self._hover = self._pressed = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self.apply_theme(self._theme)

    def apply_theme(self, t: dict) -> None:
        self._theme = t
        self.configure(bg=t["surface"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        t = self._theme
        w, h = self._width, self._height
        radius = min(h / 2, self.app.px(10))
        hover = self._hover and self._enabled
        pressed = self._pressed and self._enabled
        fill = ""
        outline = ""
        fg = t["text_dim"]
        if not self._enabled:
            fg = t["muted"]
        elif self.kind == "primary":
            fill = t["panel_hi"] if (hover or pressed) else t["panel"]
            outline = t["accent_dk"]
            fg = t["accent_hi"]
        elif self.kind == "danger":
            fill = t["panel"] if (hover or pressed) else t["surface2"]
            fg = t["danger"] if (hover or pressed) else t["text_dim"]
        else:
            fill = t["panel"] if (hover or pressed) else t["surface2"]
            fg = t["text"] if (hover or pressed) else t["text_dim"]
        if fill:
            _paint_rounded(self, "bg", w, h, radius, fill, outline, 1)
        if self._focused and self._enabled:
            _outline_rounded(self, "ring", w, h, radius, t["accent_dk"])
        self.create_text(w / 2, h / 2, text=self._text, fill=fg, font=self._font)


class RoundedPanel(tk.Canvas):
    """圆角容器：Canvas 画圆角底板，内部 body 承载真实控件。"""

    def __init__(self, master, app: "VaultApp", radius: int, padx: int, pady: int):
        super().__init__(
            master, width=1, height=1, bd=0, highlightthickness=0,
            bg=app.theme["surface"],
        )
        self.app = app
        self.radius = radius
        self.padx = padx
        self.pady = pady
        palette = DIAL_PANELS[app.theme["mode"]]
        self._fill = palette["panel"]
        self._outline = palette["panel_line"]
        self.body = tk.Frame(self, bg=self._fill)
        self.create_window(padx, pady, anchor="nw", window=self.body)
        self._size = (1, 1)
        self.body.bind("<Configure>", lambda _e: self._sync_size())
        app.themed.append(self)
        self.after_idle(self._sync_size)

    def _sync_size(self) -> None:
        try:
            if not self.winfo_exists():
                return
            w = self.body.winfo_reqwidth() + self.padx * 2
            h = self.body.winfo_reqheight() + self.pady * 2
        except tk.TclError:
            return
        if w > 2 and h > 2 and (w, h) != self._size:
            self._size = (w, h)
            self.configure(width=w, height=h)
            self.redraw()

    def redraw(self) -> None:
        w, h = self._size
        _paint_rounded(self, "bg", w, h, self.radius, self._fill, self._outline, 1)

    def apply_theme(self, t: dict) -> None:
        palette = DIAL_PANELS[t["mode"]]
        self._fill = palette["panel"]
        self._outline = palette["panel_line"]
        self.configure(bg=t["surface"])
        self.body.configure(bg=self._fill)
        self.redraw()


class RoundedEntry(tk.Canvas):
    """圆角输入框：Canvas 画胶囊底板，内部是不带边框的真实 Entry。"""

    def __init__(self, master, app: "VaultApp", textvariable, width: int = 24,
                 font=None, show: str = "", dial: bool = False):
        self.app = app
        self._dial = dial
        self._font = font or app.f_sans
        self._height = app.px(34)
        self._inset_x = app.px(10)
        self._inset_y = app.px(4)
        unit = self._font.measure("0")
        self._width = unit * width + self._inset_x * 2 + app.px(4)
        surround = (
            DIAL_PANELS[app.theme["mode"]]["panel"] if dial else app.theme["surface"]
        )
        super().__init__(
            master, width=self._width, height=self._height,
            bd=0, highlightthickness=0, takefocus=0, bg=surround,
        )
        palette = self._palette()
        self._focused = False
        self.entry = tk.Entry(
            self, textvariable=textvariable, font=self._font, width=1,
            bd=0, relief="flat", highlightthickness=0, show=show,
            bg=palette["fill"], fg=palette["text"],
            insertbackground=palette["focus"],
            selectbackground=palette["select"], selectforeground=palette["text"],
            disabledbackground=palette["fill"], disabledforeground=palette["muted"],
        )
        self._window = self.create_window(
            self._inset_x, self._height / 2, anchor="w", window=self.entry,
            width=self._width - self._inset_x * 2,
            height=self._height - self._inset_y * 2,
        )
        self.entry.bind("<FocusIn>", lambda _e: self._set_focus(True))
        self.entry.bind("<FocusOut>", lambda _e: self._set_focus(False))
        self.bind("<Configure>", self._on_configure)
        app.themed.append(self)
        self.apply_theme(app.theme)

    def _palette(self) -> dict:
        t = self.app.theme
        if self._dial:
            p = DIAL_PANELS[t["mode"]]
            return {
                "fill": p["input"], "line": p["input_line"], "focus": p["focus"],
                "text": p["text"], "muted": p["muted"],
                "select": t["select_bg"], "surround": p["panel"],
            }
        return {
            "fill": t["input_bg"], "line": t["line_strong"], "focus": t["accent"],
            "text": t["text"], "muted": t["muted"],
            "select": t["select_bg"], "surround": t["surface"],
        }

    def _on_configure(self, event) -> None:
        self._width = event.width
        self.itemconfigure(self._window, width=max(1, event.width - self._inset_x * 2))
        self.redraw()

    def _set_focus(self, focused: bool) -> None:
        self._focused = focused
        self.redraw()

    def focus_set(self) -> None:
        self.entry.focus_set()

    def apply_theme(self, t: dict) -> None:
        palette = self._palette()
        self.configure(bg=palette["surround"])
        self.entry.configure(
            bg=palette["fill"], fg=palette["text"],
            insertbackground=palette["focus"],
            selectbackground=palette["select"], selectforeground=palette["text"],
            disabledbackground=palette["fill"], disabledforeground=palette["muted"],
        )
        self.redraw()

    def redraw(self) -> None:
        palette = self._palette()
        line = palette["focus"] if self._focused else palette["line"]
        radius = min(self.app.px(10), self._height / 2)
        _paint_rounded(
            self, "bg", self._width, self._height, radius,
            palette["fill"], line, 1,
        )


class RoundedTag(tk.Canvas):
    """圆角小标签：用于 SV 徽标与「当前目标」胶囊。"""

    def __init__(self, master, app: "VaultApp", text: str, font, fill_key: str,
                 fg_key: str, padx: int, pady: int, radius: float | None = None,
                 outline_key: str | None = None, bg_key: str = "surface",
                 track: bool = True):
        self.app = app
        self._text = text
        self._font = font
        self._fill_key = fill_key
        self._fg_key = fg_key
        self._outline_key = outline_key
        self._bg_key = bg_key
        self._padx = padx
        self._pady = pady
        self._width = font.measure(text) + padx * 2
        self._height = font.metrics("linespace") + pady * 2
        self._radius = self._height / 2 if radius is None else radius
        super().__init__(
            master, width=self._width, height=self._height,
            bd=0, highlightthickness=0, bg=app.theme[bg_key],
        )
        if track:
            app.themed.append(self)
        self.apply_theme(app.theme)

    def apply_theme(self, t: dict) -> None:
        self.configure(bg=t[self._bg_key])
        self.delete("all")
        outline = t[self._outline_key] if self._outline_key else ""
        _paint_rounded(
            self, "bg", self._width, self._height, self._radius,
            t[self._fill_key], outline, 1 if outline else 0,
        )
        self.create_text(
            self._width / 2, self._height / 2, text=self._text,
            font=self._font, fill=t[self._fg_key],
        )


class DialCanvas(tk.Canvas):
    """圆盘锁背景：同心圆 + 缓慢自转的刻度环 + 铆钉。

    刻度环 150 秒转一圈；一段随环移动的高光让转动肉眼可见。
    """

    TICK_COUNT = 72
    SPIN_SECONDS = 150.0
    FRAME_MS = 50

    def __init__(self, master, app: "VaultApp"):
        super().__init__(master, bd=0, highlightthickness=0)
        self.app = app
        self._theme = app.theme
        self._dial = DIAL_PLATES[app.theme["mode"]]
        self.configure(bg=app.theme["surface"])
        self._angle = 0.0
        self._anim_job = None
        self._last_frame = 0.0
        self._tick_ids: list[int] = []
        self._ring_box: tuple[float, float, float, float] | None = None
        self._plate_key = None
        self._plate_photo = None
        self.bind("<Configure>", lambda _e: self.redraw())
        app.themed.append(self)

    def apply_theme(self, t: dict) -> None:
        self._theme = t
        self._dial = DIAL_PLATES[t["mode"]]
        self.configure(bg=t["surface"])
        self.redraw()

    def start(self) -> None:
        if not self.app._motion or self._anim_job is not None:
            return
        self._last_frame = time.monotonic()
        self._anim_job = self.after(self.FRAME_MS, self._animate)

    def stop(self) -> None:
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except tk.TclError:
                pass
            self._anim_job = None

    def _animate(self) -> None:
        self._anim_job = None
        now = time.monotonic()
        elapsed = min(0.2, max(0.0, now - self._last_frame))
        self._last_frame = now
        self._angle = (self._angle + 360.0 * elapsed / self.SPIN_SECONDS) % 360.0
        self._place_ticks()
        self._anim_job = self.after(self.FRAME_MS, self._animate)

    def redraw(self) -> None:
        self.delete("all")
        self._tick_ids = []
        self._ring_box = None
        w, h = self.winfo_width(), self.winfo_height()
        if w < 80 or h < 80:
            return
        cx, cy = w / 2, h / 2
        r = min(w, h) / 2 - self.app.px(8)
        plate = self._dial
        plate_ready = self._draw_plate(w, h, r)
        if not plate_ready:
            self.create_oval(
                cx - r, cy - r, cx + r, cy + r,
                fill=plate["plate"], outline=plate["plate_line"],
            )
            self.create_oval(
                cx - r + 4, cy - r + 4, cx + r - 4, cy + r - 4,
                outline=plate["ring"],
            )

        outer = r - self.app.px(8)
        inner = r - self.app.px(15)
        for i in range(self.TICK_COUNT):
            self._tick_ids.append(self.create_line(
                0, 0, 0, 0,
                width=2 if i % 6 == 0 else 1,
                capstyle="round",
            ))
        self._ring_box = (cx, cy, inner, outer)
        self._place_ticks()

        if not plate_ready:
            core = r * 0.6
            self.create_oval(
                cx - core, cy - core, cx + core, cy + core, outline=plate["ring"],
            )
            bolt_r = r - self.app.px(24)
            for deg in (45, 135, 225, 315):
                angle = math.radians(deg)
                bx = cx + math.cos(angle) * bolt_r
                by = cy + math.sin(angle) * bolt_r
                self.create_oval(
                    bx - 3, by - 3, bx + 3, by + 3, fill=plate["bolt"], outline="",
                )

    def _draw_plate(self, w: int, h: int, r: float) -> bool:
        """把盘面（同心圆 + 铆钉）渲染成抗锯齿位图；无 Pillow 时返回 False。"""
        plate = self._dial
        key = (
            w, h, plate["plate"], plate["plate_line"], plate["ring"], plate["bolt"],
        )
        if key == self._plate_key and self._plate_photo is not None:
            self.create_image(0, 0, anchor="nw", image=self._plate_photo)
            return True
        if not PIL_AVAILABLE:
            return False
        scale = 3
        image = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        cx, cy = w * scale / 2, h * scale / 2
        rr = r * scale
        line_width = max(1, self.app.px(1)) * scale
        draw.ellipse(
            (cx - rr, cy - rr, cx + rr, cy + rr),
            fill=plate["plate"], outline=plate["plate_line"], width=line_width,
        )
        inset = self.app.px(4) * scale
        draw.ellipse(
            (cx - rr + inset, cy - rr + inset, cx + rr - inset, cy + rr - inset),
            outline=plate["ring"], width=line_width,
        )
        core = r * 0.6 * scale
        draw.ellipse(
            (cx - core, cy - core, cx + core, cy + core),
            outline=plate["ring"], width=line_width,
        )
        bolt_r = (r - self.app.px(24)) * scale
        dot = max(1, self.app.px(3)) * scale
        for deg in (45, 135, 225, 315):
            angle = math.radians(deg)
            bx = cx + math.cos(angle) * bolt_r
            by = cy + math.sin(angle) * bolt_r
            draw.ellipse((bx - dot, by - dot, bx + dot, by + dot), fill=plate["bolt"])
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
        self._plate_photo = ImageTk.PhotoImage(image.resize((w, h), resample))
        self._plate_key = key
        self.create_image(0, 0, anchor="nw", image=self._plate_photo)
        return True

    def _place_ticks(self) -> None:
        if self._ring_box is None or not self._tick_ids:
            return
        cx, cy, inner, outer = self._ring_box
        count = len(self._tick_ids)
        step = 360.0 / count
        plate = self._dial
        major_colors = [
            _mix(plate["tick"], plate["sheen"], 0.55 * k / 7) for k in range(8)
        ]
        minor_colors = [
            _mix(plate["tick_dim"], plate["sheen"], 0.55 * k / 7) for k in range(8)
        ]
        for i, item in enumerate(self._tick_ids):
            angle = math.radians(i * step + self._angle)
            cos_a, sin_a = math.cos(angle), math.sin(angle)
            self.coords(
                item,
                cx + cos_a * inner, cy + sin_a * inner,
                cx + cos_a * outer, cy + sin_a * outer,
            )
            # 高光带绑定在第 0 根刻度上，随刻度环一起转，转圈才看得出来
            distance = min(i, count - i) * step
            glow = max(0.0, 1.0 - distance / 55.0)
            palette = major_colors if i % 6 == 0 else minor_colors
            self.itemconfigure(item, fill=palette[round(glow * 7)])


class KnobButton(tk.Canvas):
    """圆形金属旋钮：悬停时旋转并亮起，按下再转一点，松开后触发。"""

    HOVER_ANGLE = -14.0
    PRESS_ANGLE = -24.0
    HOVER_SCALE = 1.04
    PRESS_SCALE = 0.97

    def __init__(self, master, app: "VaultApp", command, text: str = "解锁"):
        self._size = app.px(104)
        super().__init__(
            master, width=self._size, height=self._size,
            bd=0, highlightthickness=0, cursor="hand2",
        )
        self.app = app
        self.command = command
        self._text = text
        self._theme = app.theme
        self._dial = DIAL_PANELS[app.theme["mode"]]
        self._enabled = True
        self._hover = False
        self._pressed = False
        self._angle = 0.0
        self._scale = 1.0
        self._anim_job = None
        self._anim_from = (0.0, 1.0)
        self._anim_to = (0.0, 1.0)
        self._anim_start = 0.0
        self._anim_duration = 0.2
        self.configure(bg=self._dial["panel"], takefocus=1)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Return>", self._on_key)
        self.bind("<space>", self._on_key)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        app.themed.append(self)
        self.redraw()

    # ---- 交互 ----
    def _on_key(self, _event):
        if self._enabled:
            self.command()
        return "break"

    def _on_press(self, _event) -> None:
        if not self._enabled:
            return
        self._pressed = True
        self._animate_to(self.PRESS_ANGLE, self.PRESS_SCALE, 0.16)

    def _on_release(self, event) -> None:
        if not self._pressed:
            return
        self._pressed = False
        inside = 0 <= event.x <= self._size and 0 <= event.y <= self._size
        hover = self._hover and self._enabled
        self._animate_to(
            self.HOVER_ANGLE if hover else 0.0,
            self.HOVER_SCALE if hover else 1.0,
            0.45,
        )
        if hover and inside:
            self.command()

    def _on_enter(self, _event) -> None:
        self._hover = True
        if self._enabled and not self._pressed:
            self._animate_to(self.HOVER_ANGLE, self.HOVER_SCALE, 0.5)

    def _on_leave(self, _event) -> None:
        self._hover = False
        self._pressed = False
        if self._enabled:
            self._animate_to(0.0, 1.0, 0.4)

    def set_text(self, text: str) -> None:
        self._text = text
        self.redraw()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            self._hover = False
            self._pressed = False
        self.configure(cursor="hand2" if enabled else "arrow")
        self._animate_to(0.0, 1.0, 0.25)

    def stop(self) -> None:
        if self._anim_job is not None:
            try:
                self.after_cancel(self._anim_job)
            except tk.TclError:
                pass
            self._anim_job = None

    # ---- 动画 ----
    def _animate_to(self, angle: float, scale: float, duration: float) -> None:
        if not self.app._motion:
            self._angle, self._scale = angle, scale
            self.redraw()
            return
        self.stop()
        self._anim_from = (self._angle, self._scale)
        self._anim_to = (angle, scale)
        self._anim_start = time.monotonic()
        self._anim_duration = max(0.01, duration)
        self._anim_job = self.after(16, self._anim_step)

    def _anim_step(self) -> None:
        self._anim_job = None
        progress = (time.monotonic() - self._anim_start) / self._anim_duration
        if progress >= 1.0:
            self._angle, self._scale = self._anim_to
            self.redraw()
            return
        eased = 1 - (1 - progress) ** 3
        a0, s0 = self._anim_from
        a1, s1 = self._anim_to
        self._angle = a0 + (a1 - a0) * eased
        self._scale = s0 + (s1 - s0) * eased
        self.redraw()
        self._anim_job = self.after(16, self._anim_step)

    # ---- 绘制 ----
    def apply_theme(self, t: dict) -> None:
        self._theme = t
        self._dial = DIAL_PANELS[t["mode"]]
        self.configure(bg=self._dial["panel"])
        self.redraw()

    def redraw(self) -> None:
        self.delete("all")
        size = self._size
        cx = cy = size / 2
        r = self.app.px(37) * self._scale
        hover = self._hover and self._enabled
        pressed = self._pressed and self._enabled
        dial = self._dial

        glow = 0.0
        if pressed:
            glow = 0.55
        elif hover:
            glow = 1.0
        if glow:
            # 用一圈圈 2px 的近似色圆环叠出柔和外发光
            for index, ratio in enumerate((0.16, 0.13, 0.10, 0.075, 0.05, 0.03)):
                ring = r + self.app.px(2 + index * 2)
                self.create_oval(
                    cx - ring, cy - ring, cx + ring, cy + ring,
                    outline=_mix(dial["panel"], dial["focus"], ratio * glow),
                    width=max(1, self.app.px(2)),
                )

        fill = dial["knob"]
        if not self._enabled:
            fill = _mix(dial["knob"], dial["panel"], 0.45)
        elif pressed:
            fill = _mix(dial["knob"], dial["panel"], 0.18)
        elif hover:
            fill = dial["knob_hi"]
        self.create_oval(
            cx - r, cy - r, cx + r, cy + r,
            fill=fill, outline=_mix(dial["focus"], dial["panel"], 0.2),
        )
        inset = max(2, self.app.px(3))
        self.create_oval(
            cx - r + inset, cy - r + inset, cx + r - inset, cy + r - inset,
            outline=_mix(fill, "#ffffff", 0.5),
        )

        angle = math.radians(self._angle - 90)
        notch_in = r * 0.5
        notch_out = r * 0.78
        self.create_line(
            cx + math.cos(angle) * notch_in, cy + math.sin(angle) * notch_in,
            cx + math.cos(angle) * notch_out, cy + math.sin(angle) * notch_out,
            fill=_mix(dial["knob_text"], fill, 0.45),
            width=max(2, self.app.px(2)), capstyle="round",
        )
        self.create_text(
            cx, cy, text=self._text, fill=dial["knob_text"],
            font=self.app.f_knob, justify="center",
        )


class PasswordDialog(tk.Toplevel):
    """口令输入弹窗，返回 dict[str, str] 或 None。"""

    def __init__(self, parent, title: str, fields: list[tuple[str, str]], theme: dict):
        super().__init__(parent)
        self.title(title)
        self.resizable(False, False)
        self.transient(parent)
        self.configure(bg=theme["surface"])
        self.result: dict[str, str] | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        self._vars: dict[str, tk.StringVar] = {}
        self._entries: list[ttk.Entry] = []
        self._show = tk.BooleanVar(value=False)

        for label, key in fields:
            row = ttk.Frame(body)
            row.pack(fill="x", pady=4)
            ttk.Label(row, text=label, width=10).pack(side="left")
            var = tk.StringVar()
            entry = ttk.Entry(row, textvariable=var, width=28, show="●")
            entry.pack(side="left", fill="x", expand=True)
            self._vars[key] = var
            self._entries.append(entry)
        if self._entries:
            self._entries[0].focus_set()

        ttk.Checkbutton(body, text="显示密码", variable=self._show, command=self._toggle_show).pack(
            anchor="e", pady=(6, 10)
        )

        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="取消", command=self._cancel).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="确定", command=self._confirm).pack(side="right")

        self.bind("<Return>", lambda _e: self._confirm())
        self.bind("<Escape>", lambda _e: self._cancel())
        self.grab_set()

    def _toggle_show(self) -> None:
        show = "" if self._show.get() else "●"
        for entry in self._entries:
            entry.configure(show=show)

    def _confirm(self) -> None:
        self.result = {k: v.get() for k, v in self._vars.items()}
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class FolderPickerDialog(tk.Toplevel):
    """选择目标文件夹。result: None=取消，""=根目录，其余为相对路径。"""

    def __init__(self, parent, folders: list[str], theme: dict):
        super().__init__(parent)
        self.title("移动到…")
        self.resizable(False, False)
        self.transient(parent)
        self.configure(bg=theme["surface"])
        self.result: str | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="目标文件夹：").pack(anchor="w")
        self._combo = ttk.Combobox(
            body, values=[ROOT_LABEL] + folders, state="readonly", width=36
        )
        self._combo.pack(fill="x", pady=(4, 12))
        self._combo.current(0)

        buttons = ttk.Frame(body)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="取消", command=self._cancel).pack(side="right", padx=(6, 0))
        ttk.Button(buttons, text="确定", command=self._confirm).pack(side="right")

        self.bind("<Return>", lambda _e: self._confirm())
        self.bind("<Escape>", lambda _e: self._cancel())
        self.grab_set()

    def _confirm(self) -> None:
        value = self._combo.get()
        self.result = "" if value == ROOT_LABEL else value
        self.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.destroy()


class VaultApp:
    PANEL_RELY = 0.5

    def __init__(self):
        enable_high_dpi()
        self.root = TkinterDnD.Tk() if DND_AVAILABLE else tk.Tk()
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self._scale = 1.0
        self._apply_dpi()
        self._motion = animations_enabled()
        self._intro_played = False
        self._intro_job = None
        self.root.geometry(f"{self._px(860)}x{self._px(580)}")
        self.root.minsize(self._px(680), self._px(480))

        # 主题状态：从便携 settings.json 读取，默认深色
        self.settings = self._load_settings()
        self.theme_mode = self.settings["theme"]
        self._resolved_theme = (
            detect_system_theme() if self.theme_mode == "auto" else self.theme_mode
        )
        self.theme = THEMES[self._resolved_theme]
        self.themed: list = []            # 自带 apply_theme 的控件
        self._widget_roles: list = []     # (widget, {option: 主题键})
        self._dial_roles: list = []       # (widget, {option: 锁盘配色键})
        self._init_fonts()
        self._init_ttk()
        self.root.configure(bg=self.theme["surface"])
        self._folder_icon = make_folder_icon(self._px(16), self.theme["folder"], self.theme["surface"])
        self._file_icon = make_file_icon(self._px(16), self.theme["file"], self.theme["surface"])

        self.vault = Vault(VAULT_DIR)
        self._last_activity = time.monotonic()
        self._busy = False
        self._auto_lock_job = None
        self._open_folders: set[str] = set()
        self._sort_column = "name"          # name | size | mtime
        self._sort_desc = False
        self._search_job = None
        self._workspace_dir: Path | None = None
        self._opened: dict[str, dict] = {}   # fid -> {path, rel, size, mtime}
        self._purge_stale_workspaces()

        self._lock_frame = self._build_lock_view()
        self._main_frame = self._build_main_view()

        self._bind_activity()
        if DND_AVAILABLE:
            self._register_drop(self.root)

        self._apply_theme()
        self._show_lock(create=not Vault.exists(VAULT_DIR))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._theme_watch_job = self.root.after(4000, self._watch_system_theme)

    # ================= 字体 / 主题 =================
    def _init_fonts(self) -> None:
        available = set(tkfont.families(self.root))
        default_family = tkfont.nametofont("TkDefaultFont").actual("family")
        sans_candidates = (
            "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Noto Sans SC",
            "Noto Sans CJK SC", "WenQuanYi Micro Hei", "DejaVu Sans",
        )
        mono_candidates = (
            "Cascadia Mono", "Consolas", "JetBrains Mono", "Menlo",
            "DejaVu Sans Mono", "Courier New",
        )
        self._sans_family = next((f for f in sans_candidates if f in available), default_family)
        self._mono_family = next((f for f in mono_candidates if f in available), default_family)

        self.f_sans = tkfont.Font(self.root, family=self._sans_family, size=10)
        self.f_small = tkfont.Font(self.root, family=self._sans_family, size=9)
        self.f_tiny = tkfont.Font(self.root, family=self._sans_family, size=8)
        self.f_display = tkfont.Font(self.root, family=self._sans_family, size=20, weight="bold")
        self.f_knob = tkfont.Font(self.root, family=self._sans_family, size=9, weight="bold")
        self.f_mono = tkfont.Font(self.root, family=self._mono_family, size=9)
        self.f_mono_sm = tkfont.Font(self.root, family=self._mono_family, size=8)

    def _init_ttk(self) -> None:
        self._style = ttk.Style(self.root)
        try:
            self._style.theme_use("clam")
        except tk.TclError:
            pass

    def _configure_ttk(self, t: dict) -> None:
        s = self._style
        s.configure("TFrame", background=t["surface"])
        s.configure("TLabel", background=t["surface"], foreground=t["text"])
        s.configure(
            "TButton", background=t["panel"], foreground=t["text"], borderwidth=0,
            focuscolor=t["panel"], padding=(12, 6), font=self.f_sans, relief="flat",
        )
        s.map(
            "TButton",
            background=[("active", t["panel_hi"])],
            foreground=[("disabled", t["muted"])],
        )
        s.configure(
            "TEntry", fieldbackground=t["input_bg"], foreground=t["text"],
            insertcolor=t["accent"], bordercolor=t["line_strong"],
            lightcolor=t["line"], darkcolor=t["surface"], padding=(8, 6),
        )
        s.configure(
            "TCombobox", fieldbackground=t["input_bg"], background=t["panel"],
            foreground=t["text"], arrowcolor=t["muted"], bordercolor=t["line_strong"],
        )
        s.map("TCombobox", fieldbackground=[("readonly", t["input_bg"])],
              foreground=[("readonly", t["text"])])
        s.configure(
            "TCheckbutton", background=t["surface"], foreground=t["text_dim"],
            focuscolor=t["surface"],
        )
        s.map("TCheckbutton", background=[("active", t["surface"])])

        s.configure(
            "Treeview", background=t["surface"], fieldbackground=t["surface"],
            foreground=t["text_dim"], borderwidth=0, relief="flat",
            bordercolor=t["surface"], lightcolor=t["surface"], darkcolor=t["surface"],
            rowheight=self._px(30), font=self.f_sans,
        )
        # 去掉 clam 主题在树控件周围画的浅色边框
        s.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        s.map(
            "Treeview",
            background=[("selected", t["select_bg"])],
            foreground=[("selected", t["text"])],
        )
        s.configure(
            "Treeview.Heading", background=t["surface"], foreground=t["text_dim"],
            relief="flat", borderwidth=0, font=self.f_small, padding=(6, 7),
        )
        s.map(
            "Treeview.Heading",
            background=[("active", t["panel"])],
            foreground=[("active", t["accent"])],
        )
        s.configure(
            "Busy.Horizontal.TProgressbar", background=t["accent"],
            troughcolor=t["line"], bordercolor=t["surface"],
            lightcolor=t["accent"], darkcolor=t["accent"], thickness=3,
        )

    def px(self, value: float) -> int:
        return self._px(value)

    def _px(self, value: float) -> int:
        return max(1, int(round(value * self._scale)))

    def _track(self, widget, **roles):
        """登记普通控件的主题色角色，供主题切换时统一刷新。"""
        self._widget_roles.append((widget, roles))
        return widget

    def _track_dial(self, widget, **roles):
        """登记锁盘面板控件的配色，随主题在近黑金属与石墨灰之间切换。"""
        self._dial_roles.append((widget, roles))
        return widget

    def _apply_theme(self, resolved: str | None = None) -> None:
        if resolved is None:
            resolved = detect_system_theme() if self.theme_mode == "auto" else self.theme_mode
        self._resolved_theme = resolved
        t = THEMES[resolved]
        self.theme = t

        self._configure_ttk(t)
        self.root.configure(bg=t["surface"])

        for widget, roles in self._widget_roles:
            try:
                widget.configure(**{opt: t[key] for opt, key in roles.items()})
            except tk.TclError:
                pass

        palette = DIAL_PANELS[t["mode"]]
        for widget, roles in self._dial_roles:
            try:
                widget.configure(**{opt: palette[key] for opt, key in roles.items()})
            except tk.TclError:
                pass

        for widget in list(self.themed):
            try:
                widget.apply_theme(t)
            except tk.TclError:
                pass

        self._folder_icon = make_folder_icon(self._px(16), t["folder"], t["surface"])
        self._file_icon = make_file_icon(self._px(16), t["file"], t["surface"])
        self._draw_lock_bar()

        if hasattr(self, "_tree"):
            self._tree.tag_configure("folder", foreground=t["text"])
            self._tree.tag_configure("file", foreground=t["text_dim"])
            self._render_crumb()
            if self.vault.is_unlocked:
                self._refresh()

        self._schedule_titlebar_update(resolved)

    def _schedule_titlebar_update(self, resolved: str) -> None:
        """延迟同步原生标题栏配色，避免窗口尚未映射。"""
        if getattr(self, "_titlebar_job", None):
            try:
                self.root.after_cancel(self._titlebar_job)
            except tk.TclError:
                pass
        self._titlebar_job = self.root.after(
            60, lambda: self._set_native_titlebar_dark(resolved == "dark")
        )

    def _set_native_titlebar_dark(self, dark: bool) -> None:
        if sys.platform != "win32":
            return
        try:
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            value = ctypes.c_int(1 if dark else 0)
            for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE（不同系统版本编号不同）
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(value), ctypes.sizeof(value)
                ) == 0:
                    break
            # Windows 11：让原生窗口边框也使用圆角（旧系统会直接忽略）
            round_corner = ctypes.c_int(2)  # DWMWCP_ROUND
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, 33, ctypes.byref(round_corner), ctypes.sizeof(round_corner)
            )
        except Exception:
            pass

    def _load_settings(self) -> dict:
        """读取便携设置；文件缺失或损坏时回退默认值。"""
        settings = dict(DEFAULT_SETTINGS)
        try:
            raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return settings
        if isinstance(raw, dict) and raw.get("theme") in THEME_MODE_KEYS:
            settings["theme"] = raw["theme"]
        return settings

    def _save_settings(self) -> None:
        """把设置写回程序目录；目录只读时静默忽略。"""
        self.settings["theme"] = self.theme_mode
        try:
            SETTINGS_PATH.write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass

    def set_theme_mode(self, mode: str) -> None:
        if mode not in THEME_MODE_KEYS:
            return
        self.theme_mode = mode
        self._apply_theme()
        self._save_settings()

    def _watch_system_theme(self) -> None:
        self._theme_watch_job = self.root.after(4000, self._watch_system_theme)
        if self.theme_mode == "auto":
            system_theme = detect_system_theme()
            if system_theme != self._resolved_theme:
                self._apply_theme(system_theme)
                self._sync_theme_switches()

    def _sync_theme_switches(self) -> None:
        for widget in list(self.themed):
            if isinstance(widget, ThemeSwitch):
                widget.apply_theme(self.theme)

    # ================= DPI 缩放 =================
    def _apply_dpi(self) -> None:
        """按显示器真实 DPI 设置 Tk 缩放，使 ttk 控件与字体尺寸匹配屏幕。"""
        dpi = 96.0
        try:
            dpi = float(self.root.winfo_fpixels("1i"))
        except tk.TclError:
            pass
        if sys.platform == "win32":
            try:
                dpi = max(dpi, float(ctypes.windll.user32.GetDpiForSystem()))
            except Exception:
                pass
        dpi = max(96.0, dpi)
        self._scale = dpi / 96.0
        try:
            self.root.tk.call("tk", "scaling", dpi / 72.0)
        except tk.TclError:
            pass

    # ================= 界面构建 =================
    def _build_lock_view(self) -> tk.Frame:
        t = self.theme
        frame = tk.Frame(self.root, bg=t["surface"])
        self._track(frame, bg="surface")

        top = tk.Frame(frame, bg=t["surface"])
        top.pack(fill="x", padx=self._px(20), pady=(self._px(12), 0))
        self._track(top, bg="surface")
        brand_line = tk.Label(
            top, text="SECUREVAULT · PORTABLE", font=self.f_mono_sm,
            bg=t["surface"], fg=t["muted"],
        )
        brand_line.pack(side="left")
        self._track(brand_line, bg="surface", fg="muted")
        lock_switch = ThemeSwitch(top, self)
        lock_switch.pack(side="right")

        body = tk.Frame(frame, bg=t["surface"])
        body.pack(fill="both", expand=True)
        self._track(body, bg="surface")
        body.grid_columnconfigure(0, weight=1)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)

        left = tk.Frame(body, bg=t["surface"])
        left.grid(row=0, column=0, sticky="nsew",
                  padx=(self._px(44), self._px(12)), pady=(self._px(20), self._px(26)))
        self._track(left, bg="surface")

        mark = RoundedTag(
            left, self, "SV", self.f_mono, "mark_bg", "mark_fg",
            padx=self._px(10), pady=self._px(8), radius=self._px(9),
        )
        mark.pack(anchor="w")

        title = tk.Label(
            left, text=APP_NAME, font=self.f_display, bg=t["surface"], fg=t["text"],
        )
        title.pack(anchor="w", pady=(self._px(18), 0))
        self._track(title, bg="surface", fg="text")

        subtitle = tk.Label(
            left, text="在你的移动存储上，创建一个只有密码才能打开的私人空间。",
            font=self.f_small, bg=t["surface"], fg=t["text_dim"],
            wraplength=self._px(300), justify="left",
        )
        subtitle.pack(anchor="w", pady=(self._px(10), 0))
        self._track(subtitle, bg="surface", fg="text_dim")

        specs = tk.Frame(left, bg=t["surface"])
        specs.pack(fill="x", pady=(self._px(26), 0))
        self._track(specs, bg="surface")
        self._spec_row(specs, "自动锁定", self._format_auto_lock(), mono=True)
        self._spec_row(specs, "保险箱位置", str(VAULT_DIR), mono=False, wrap=self._px(210))

        left_spacer = tk.Frame(left, bg=t["surface"])
        left_spacer.pack(fill="both", expand=True)
        self._track(left_spacer, bg="surface")

        hint_text = "拖拽文件或文件夹即可加密保存" if DND_AVAILABLE else "此构建未启用拖拽，请使用“添加文件”按钮"
        hint = tk.Label(left, text=hint_text, font=self.f_tiny, bg=t["surface"], fg=t["muted"])
        hint.pack(anchor="w")
        self._track(hint, bg="surface", fg="muted")

        right = tk.Frame(body, bg=t["surface"])
        right.grid(row=0, column=1, sticky="nsew",
                   padx=(0, self._px(16)), pady=(self._px(4), self._px(10)))
        self._track(right, bg="surface")

        self._dial = DialCanvas(right, self)
        self._dial.pack(fill="both", expand=True)

        dial = DIAL_PANELS[t["mode"]]
        panel = RoundedPanel(
            right, self, radius=self._px(16), padx=self._px(17), pady=self._px(14),
        )
        panel.place(relx=0.5, rely=self.PANEL_RELY, anchor="center")
        self._lock_panel = panel
        panel_body = panel.body

        pw_head = tk.Frame(panel_body, bg=dial["panel"])
        pw_head.pack(fill="x")
        self._track_dial(pw_head, bg="panel")

        pw_label = tk.Label(
            pw_head, text="主密码", font=self.f_tiny, bg=dial["panel"], fg=dial["muted"],
            anchor="w",
        )
        pw_label.pack(side="left")
        self._track_dial(pw_label, bg="panel", fg="muted")

        self._show_pw = tk.BooleanVar(value=False)
        self._show_chk = tk.Checkbutton(
            pw_head, text="显示密码", variable=self._show_pw, command=self._toggle_lock_show,
            font=self.f_tiny, bg=dial["panel"], fg=dial["muted"],
            activebackground=dial["panel"], activeforeground=dial["text"],
            selectcolor=dial["input"], bd=0, highlightthickness=0, cursor="hand2",
        )
        self._track_dial(
            self._show_chk, bg="panel", fg="muted", activebackground="panel",
            activeforeground="text", selectcolor="input",
        )
        self._show_chk.pack(side="right")

        self._pw_var = tk.StringVar()
        self._pw_entry = self._make_entry(panel_body, self._pw_var)
        self._pw_entry.pack(fill="x", pady=(self._px(3), self._px(8)))

        self._pw2_var = tk.StringVar()
        self._pw2_label = tk.Label(
            panel_body, text="确认密码", font=self.f_tiny, bg=dial["panel"], fg=dial["muted"],
            anchor="w",
        )
        self._pw2_label.pack(fill="x")
        self._track_dial(self._pw2_label, bg="panel", fg="muted")
        self._pw2_entry = self._make_entry(panel_body, self._pw2_var)
        self._pw2_entry.pack(fill="x", pady=(self._px(3), self._px(8)))

        self._lock_btn = KnobButton(panel_body, self, self._on_lock_action, "解锁")
        self._lock_btn.pack(pady=(self._px(2), 0))

        dial_hint = tk.Label(
            right, text="内容仅保存在本地", font=self.f_tiny,
            bg=t["surface"], fg=t["muted"],
        )
        dial_hint.place(relx=0.5, rely=1.0, anchor="s")
        self._track(dial_hint, bg="surface", fg="muted")

        self._pw_entry.entry.bind("<Return>", lambda _e: self._on_lock_action())
        self._pw2_entry.entry.bind("<Return>", lambda _e: self._on_lock_action())
        self._is_create = not Vault.exists(VAULT_DIR)
        return frame

    def _spec_row(self, parent: tk.Frame, key: str, value: str, mono: bool, wrap: int = 0) -> None:
        t = self.theme
        row = tk.Frame(parent, bg=t["surface"])
        row.pack(fill="x")
        self._track(row, bg="surface")
        k = tk.Label(row, text=key, font=self.f_small, bg=t["surface"], fg=t["muted"])
        k.pack(side="left")
        self._track(k, bg="surface", fg="muted")
        opts = dict(text=value, font=self.f_mono if mono else self.f_mono_sm,
                    bg=t["surface"], fg=t["text"] if mono else t["text_dim"],
                    anchor="e", justify="right")
        if wrap:
            opts["wraplength"] = wrap
        v = tk.Label(row, **opts)
        v.pack(side="right")
        self._track(v, bg="surface", fg="text" if mono else "text_dim")
        line = tk.Frame(parent, bg=t["line"], height=1)
        line.pack(fill="x", pady=(self._px(8), self._px(8)))
        self._track(line, bg="line")

    def _make_entry(self, parent, var: tk.StringVar) -> RoundedEntry:
        """锁盘内的密码输入框：深色主题近黑，浅色主题石墨灰。"""
        return RoundedEntry(
            parent, self, textvariable=var, width=20, font=self.f_mono,
            show="●", dial=True,
        )

    def _build_main_view(self) -> tk.Frame:
        t = self.theme
        frame = tk.Frame(self.root, bg=t["surface"])
        self._track(frame, bg="surface")

        toolbar = tk.Frame(frame, bg=t["surface"])
        toolbar.pack(fill="x", padx=self._px(14), pady=(self._px(10), self._px(6)))
        self._track(toolbar, bg="surface")

        self._buttons: list[TextButton] = []
        left_defs = (
            ("新建文件夹", self._on_new_folder, "normal"),
            ("添加文件", self._on_add_files, "normal"),
            ("导出", self._on_export_selected, "normal"),
        )
        for text, command, kind in left_defs:
            btn = TextButton(toolbar, self, text, command, kind)
            btn.pack(side="left", padx=(0, self._px(2)))
            self._buttons.append(btn)

        left_sep = tk.Frame(toolbar, width=1, height=self._px(18), bg=t["line"])
        left_sep.pack(side="left", padx=self._px(8))
        self._track(left_sep, bg="line")

        danger_btn = TextButton(toolbar, self, "删除", self._on_delete, "danger")
        danger_btn.pack(side="left", padx=(0, self._px(2)))
        self._buttons.append(danger_btn)

        theme_switch = ThemeSwitch(toolbar, self)
        theme_switch.pack(side="right", padx=(self._px(8), 0))
        right_sep = tk.Frame(toolbar, width=1, height=self._px(18), bg=t["line"])
        right_sep.pack(side="right", padx=self._px(6))
        self._track(right_sep, bg="line")

        lock_btn = TextButton(toolbar, self, "锁定", self._on_lock_now, "primary")
        lock_btn.pack(side="right", padx=(0, self._px(4)))
        self._buttons.append(lock_btn)

        pwd_btn = TextButton(toolbar, self, "修改密码", self._on_change_password, "normal")
        pwd_btn.pack(side="right", padx=(0, self._px(2)))
        self._buttons.append(pwd_btn)

        self._progress = ttk.Progressbar(
            toolbar, mode="indeterminate", length=self._px(110),
            style="Busy.Horizontal.TProgressbar",
        )

        search_bar = tk.Frame(frame, bg=t["surface"])
        search_bar.pack(fill="x", padx=self._px(16), pady=(0, self._px(6)))
        self._track(search_bar, bg="surface")

        search_label = tk.Label(
            search_bar, text="搜索", font=self.f_small, bg=t["surface"], fg=t["muted"],
        )
        search_label.pack(side="left", padx=(0, self._px(8)))
        self._track(search_label, bg="surface", fg="muted")

        self._search_var = tk.StringVar()
        self._search_entry = RoundedEntry(
            search_bar, self, textvariable=self._search_var, width=26,
            font=self.f_sans, show="", dial=False,
        )
        self._search_entry.pack(side="left")
        self._search_entry.entry.bind("<KeyRelease>", self._on_search_changed)
        self._search_entry.entry.bind("<Return>", lambda _e: self._apply_search())
        self._search_entry.entry.bind("<Escape>", lambda _e: self._clear_search())

        clear_btn = TextButton(search_bar, self, "清除", self._clear_search)
        clear_btn.pack(side="left", padx=(self._px(6), 0))

        dnd_hint = "拖入文件 / 文件夹即可加密 · 双击文件直接打开" if DND_AVAILABLE else "双击文件可直接打开"
        search_hint = tk.Label(
            search_bar, text=dnd_hint, font=self.f_tiny, bg=t["surface"], fg=t["muted"],
        )
        search_hint.pack(side="right")
        self._track(search_hint, bg="surface", fg="muted")

        crumb_row = tk.Frame(frame, bg=t["surface"])
        crumb_row.pack(fill="x", padx=self._px(16), pady=(0, self._px(6)))
        self._track(crumb_row, bg="surface")
        self._crumb_frame = crumb_row

        tree_wrap = tk.Frame(frame, bg=t["surface"])
        tree_wrap.pack(fill="both", expand=True, padx=self._px(8))
        self._track(tree_wrap, bg="surface")

        self._tree = ttk.Treeview(
            tree_wrap, columns=("size", "mtime"), show="tree headings", selectmode="extended",
        )
        self._tree.heading("#0", text="名称", anchor="w", command=lambda: self._on_sort("name"))
        self._tree.heading("size", text="大小", anchor="e", command=lambda: self._on_sort("size"))
        self._tree.heading("mtime", text="修改时间", anchor="w", command=lambda: self._on_sort("mtime"))
        self._update_headings()
        self._tree.column("#0", width=self._px(420), anchor="w")
        self._tree.column("size", width=self._px(110), anchor="e")
        self._tree.column("mtime", width=self._px(170), anchor="w")
        self._tree.tag_configure("folder", foreground=t["text"])
        self._tree.tag_configure("file", foreground=t["text_dim"])

        vsb = SlimScrollbar(tree_wrap, self, self._tree.yview)
        self._tree.configure(yscrollcommand=vsb.set)
        self._tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self._vsb = vsb

        self._tree.bind("<Double-1>", self._on_tree_double_click)
        self._tree.bind("<Button-1>", self._on_tree_click, add="+")
        self._tree.bind("<MouseWheel>", lambda e: self._tree.yview_scroll(int(-e.delta / 120), "units"), add="+")
        self._tree.bind("<Escape>", lambda _e: self._clear_selection())
        self._tree.bind("<Delete>", lambda _e: self._on_delete())
        self._tree.bind("<F2>", lambda _e: self._on_rename())
        self._tree.bind("<<TreeviewOpen>>", lambda _e: self._remember_open(True))
        self._tree.bind("<<TreeviewClose>>", lambda _e: self._remember_open(False))
        self._tree.bind("<<TreeviewSelect>>", lambda _e: self._render_crumb())

        self._menu = tk.Menu(self.root, tearoff=0)
        self._menu.add_command(label="打开", command=self._on_open_selected)
        self._menu.add_command(label="导出到本地…", command=self._on_export_selected)
        self._menu.add_command(label="移动到…", command=self._on_move)
        self._menu.add_command(label="重命名", command=self._on_rename)
        self._menu.add_separator()
        self._menu.add_command(label="删除", command=self._on_delete)
        self._menu.add_separator()
        self._menu.add_command(label="新建文件夹", command=self._on_new_folder)
        self._tree.bind("<Button-3>", self._on_tree_right_click)

        divider = tk.Frame(frame, bg=t["line"], height=1)
        divider.pack(fill="x")
        self._track(divider, bg="line")

        status = tk.Frame(frame, bg=t["surface"])
        status.pack(fill="x", padx=self._px(16), pady=self._px(8))
        self._track(status, bg="surface")

        self._status_var = tk.StringVar(value="就绪")
        self._status_label = tk.Label(
            status, textvariable=self._status_var, font=self.f_small,
            bg=t["surface"], fg=t["text_dim"],
        )
        self._status_label.pack(side="left")
        self._track(self._status_label, bg="surface", fg="text_dim")

        self._lock_bar = tk.Canvas(
            status, width=self._px(56), height=self._px(4), bd=0, highlightthickness=0,
        )
        self._lock_bar.pack(side="right")
        self._track(self._lock_bar, bg="surface")
        self._lock_ratio = 1.0
        self._draw_lock_bar()

        self._lock_var = tk.StringVar(value="")
        self._lock_label = tk.Label(
            status, textvariable=self._lock_var, font=self.f_mono,
            bg=t["surface"], fg=t["text_dim"],
        )
        self._lock_label.pack(side="right", padx=(0, self._px(10)))
        self._track(self._lock_label, bg="surface", fg="text_dim")

        if DND_AVAILABLE:
            self._register_drop(frame)
            self._register_drop(self._tree)
        return frame

    def _format_auto_lock(self) -> str:
        minutes, seconds = divmod(int(DEFAULT_AUTO_LOCK), 60)
        return f"{minutes:02d}:{seconds:02d} 空闲"

    def _draw_lock_bar(self) -> None:
        """状态栏的自动锁定倒计时细条（Canvas 自绘，保证 3px 高度）。"""
        if not hasattr(self, "_lock_bar"):
            return
        t = self.theme
        w, h = self._px(56), self._px(4)
        self._lock_bar.configure(bg=t["surface"], width=w, height=h)
        self._lock_bar.delete("all")
        y = h / 2
        thickness = max(2, h - 1)
        self._lock_bar.create_line(
            1, y, w - 1, y, fill=t["line"], width=thickness, capstyle="round",
        )
        filled = max(2, int(w * max(0.0, min(1.0, self._lock_ratio))))
        self._lock_bar.create_line(
            1, y, filled, y, fill=t["accent"], width=thickness, capstyle="round",
        )

    def _render_crumb(self) -> None:
        """刷新面包屑与「当前目标」标签。"""
        if not hasattr(self, "_crumb_frame"):
            return
        t = self.theme
        for child in self._crumb_frame.winfo_children():
            child.destroy()
        folder = self._current_folder()
        segments = ["根目录"] + (folder.split("/") if folder else [])
        for index, segment in enumerate(segments):
            last = index == len(segments) - 1
            label = tk.Label(
                self._crumb_frame, text=segment, font=self.f_small,
                bg=t["surface"], fg=t["accent_hi"] if last else t["muted"],
            )
            label.pack(side="left")
            if not last:
                sep = tk.Label(
                    self._crumb_frame, text="/", font=self.f_mono_sm,
                    bg=t["surface"], fg=t["line_strong"],
                )
                sep.pack(side="left", padx=self._px(6))

        target_name = name_of(folder) if folder else "根目录"
        chip = RoundedTag(
            self._crumb_frame, self, f"当前目标 · {target_name}", self.f_tiny,
            "chip_bg", "accent_hi", padx=self._px(9), pady=self._px(3),
            outline_key="accent_dk", track=False,
        )
        chip.pack(side="right")

    # ================= 拖拽 =================
    def _register_drop(self, widget) -> None:
        try:
            widget.drop_target_register(DND_FILES)
            widget.dnd_bind("<<Drop>>", self._on_drop)
        except Exception:
            pass

    def _on_drop(self, event) -> str:
        if not self.vault.is_unlocked or self._busy:
            return "break"
        try:
            paths = self.root.tk.splitlist(event.data)
        except tk.TclError:
            paths = [event.data]
        self._import_paths(paths, self._current_folder())
        return "break"

    # ================= 锁定 / 解锁 界面切换 =================
    def _show_lock(self, create: bool) -> None:
        self._is_create = create
        self._main_frame.pack_forget()
        self._lock_frame.pack(fill="both", expand=True)
        self._pw_var.set("")
        self._pw2_var.set("")
        if create:
            self._lock_btn.set_text("创建保险箱")
            self._pw2_label.pack(fill="x", before=self._lock_btn)
            self._pw2_entry.pack(
                fill="x", pady=(self._px(3), self._px(8)), before=self._lock_btn
            )
        else:
            self._lock_btn.set_text("解锁")
            self._pw2_label.pack_forget()
            self._pw2_entry.pack_forget()
        if getattr(self, "_focus_job", None):
            try:
                self.root.after_cancel(self._focus_job)
            except tk.TclError:
                pass
        self._focus_job = self.root.after(100, self._focus_pw_entry)
        self._dial.start()
        self._play_lock_intro()

    def _play_lock_intro(self) -> None:
        """锁定界面入场：首次淡入窗口，密码面板从下方轻微上浮。"""
        panel = getattr(self, "_lock_panel", None)
        if panel is None:
            return
        if self._intro_job is not None:
            try:
                self.root.after_cancel(self._intro_job)
            except tk.TclError:
                pass
            self._intro_job = None
        base = self.PANEL_RELY
        first = not self._intro_played
        self._intro_played = True
        if not self._motion:
            panel.place_configure(rely=base)
            return
        offset = 0.035 if first else 0.018
        duration = 0.55 if first else 0.36
        started = time.monotonic()
        if first:
            try:
                self.root.attributes("-alpha", 0.2)
            except tk.TclError:
                pass

        def step() -> None:
            progress = min(1.0, (time.monotonic() - started) / duration)
            eased = 1 - (1 - progress) ** 3
            panel.place_configure(rely=base + offset * (1 - eased))
            if first:
                try:
                    self.root.attributes("-alpha", 0.2 + 0.8 * eased)
                except tk.TclError:
                    pass
            if progress < 1.0:
                self._intro_job = self.root.after(16, step)
            else:
                self._intro_job = None

        self._intro_job = self.root.after(16, step)

    def _focus_pw_entry(self) -> None:
        try:
            if self._pw_entry.winfo_exists():
                self._pw_entry.focus_set()
        except tk.TclError:
            pass

    def _show_main(self) -> None:
        self._dial.stop()
        if self._intro_job is not None:
            try:
                self.root.after_cancel(self._intro_job)
            except tk.TclError:
                pass
            self._intro_job = None
        self._lock_panel.place_configure(rely=self.PANEL_RELY)
        try:
            self.root.attributes("-alpha", 1.0)
        except tk.TclError:
            pass
        self._lock_frame.pack_forget()
        self._main_frame.pack(fill="both", expand=True)
        self._open_folders = set()
        self._search_var.set("")
        self._last_activity = time.monotonic()
        self._lock_ratio = 1.0
        self._draw_lock_bar()
        self._refresh()
        self._render_crumb()
        self._schedule_tick()

    def _toggle_lock_show(self) -> None:
        show = "" if self._show_pw.get() else "●"
        self._pw_entry.entry.configure(show=show)
        self._pw2_entry.entry.configure(show=show)

    def _on_lock_action(self) -> None:
        password = self._pw_var.get()
        if self._is_create:
            if password != self._pw2_var.get():
                messagebox.showwarning("提示", "两次输入的密码不一致", parent=self.root)
                return
            if len(password) < 8:
                messagebox.showwarning("提示", "主密码至少需要 8 个字符", parent=self.root)
                return
            try:
                self.vault = Vault.create(VAULT_DIR, password)
            except VaultError as exc:
                messagebox.showerror("创建失败", str(exc), parent=self.root)
                return
            self._pw_var.set("")
            self._pw2_var.set("")
            self._show_main()
            messagebox.showinfo("完成", "保险箱已创建，把文件或文件夹拖进窗口即可加密保存。", parent=self.root)
        else:
            if not password:
                return

            def work():
                return self.vault.unlock(password)

            def done(ok):
                self._pw_var.set("")
                if ok:
                    self._show_main()
                else:
                    messagebox.showerror("解锁失败", "密码错误，请重试。", parent=self.root)

            self._run_async(work, done, "正在校验密码…")

    def _on_lock_now(self) -> None:
        saved, failed = self._sync_open_files()
        self.vault.lock()
        if self._auto_lock_job:
            self.root.after_cancel(self._auto_lock_job)
            self._auto_lock_job = None
        self._cleanup_workspace()
        self._open_folders = set()
        self._lock_var.set("")
        self._lock_ratio = 0.0
        self._draw_lock_bar()
        self._show_lock(create=False)
        if failed:
            messagebox.showwarning(
                "部分改动未能回存",
                "以下文件正被其它程序占用，改动未写回保险箱：\n\n" + "\n".join(failed[:10]),
                parent=self.root,
            )
        self._set_status(f"已锁定（回存 {saved} 个改动文件）" if saved else "已锁定")

    # ================= 选择辅助 =================
    def _selected_file_ids(self) -> list[str]:
        return [iid[len(FILE_PREFIX):] for iid in self._tree.selection() if iid.startswith(FILE_PREFIX)]

    def _selected_folder_paths(self) -> list[str]:
        return [iid[len(FOLDER_PREFIX):] for iid in self._tree.selection() if iid.startswith(FOLDER_PREFIX)]

    def _current_folder(self) -> str:
        """当前上下文文件夹：选中文件夹时为其本身，选中文件时为其所在目录。"""
        folders = self._selected_folder_paths()
        if folders:
            return folders[0]
        for iid in self._tree.selection():
            if iid.startswith(FILE_PREFIX):
                parent = self._tree.parent(iid)
                return parent[len(FOLDER_PREFIX):] if parent.startswith(FOLDER_PREFIX) else ""
        return ""

    def _on_tree_click(self, event) -> None:
        """点击树的空白区域时取消选择，回到根目录上下文。"""
        if self._tree.identify_row(event.y):
            return
        if self._tree.identify_region(event.x, event.y) in ("heading", "separator"):
            return
        self._clear_selection()

    def _clear_selection(self) -> None:
        selection = self._tree.selection()
        if selection:
            self._tree.selection_remove(*selection)
        self._tree.focus("")
        self._render_crumb()

    # ================= 导入（保留目录结构）=================
    def _on_new_folder(self) -> None:
        name = simpledialog.askstring("新建文件夹", "文件夹名：", parent=self.root)
        if not name:
            return
        parent = self._current_folder()
        target = f"{parent}/{name}" if parent else name

        def work():
            return self.vault.create_folder(target)

        def done(rel):
            if parent:
                self._open_folders.add(parent)
            self._open_folders |= set(ancestors_of(rel))
            self._refresh()
            self._set_status(f"已创建文件夹：{rel}")

        self._run_async(work, done, "正在创建文件夹…")

    def _on_add_files(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.root, title="选择要加密保存的文件")
        if paths:
            self._import_paths(list(paths), self._current_folder())

    def _collect_items(self, paths: list[str], dest: str) -> list[tuple[Path, str]]:
        """把待导入的路径整理成 (源文件, 保险箱内相对路径) 列表，目录层级原样保留。"""
        base = f"{dest}/" if dest else ""
        items: list[tuple[Path, str]] = []
        for raw in paths:
            path = Path(raw)
            if path.is_file():
                items.append((path, base + path.name))
            elif path.is_dir():
                prefix = base + path.name
                for sub in sorted(p for p in path.rglob("*") if p.is_file()):
                    rel = sub.relative_to(path).as_posix()
                    items.append((sub, f"{prefix}/{rel}"))
        return items

    def _import_paths(self, paths: list[str], dest: str) -> None:
        items = self._collect_items(paths, dest)
        if not items:
            return
        if dest:
            self._open_folders.add(dest)

        def work():
            return self.vault.add_files(items)

        def done(result):
            added, failed = result
            self._refresh()
            self._set_status(f"已加密保存 {added} 个文件")
            if failed:
                lines = [f"{name}：{reason}" for name, reason in failed[:10]]
                messagebox.showwarning(
                    "部分文件未能保存", "以下文件保存失败：\n" + "\n".join(lines), parent=self.root,
                )

        self._run_async(work, done, f"正在加密 {len(items)} 个文件…")

    # ================= 导出（保留目录结构）=================
    def _selected_export_items(self) -> list[tuple[str, str]]:
        """返回 (fid, 保险箱内相对路径) 列表，选中文件夹时包含其全部后代文件。"""
        entries = {item["fid"]: item for item in self.vault.list_files()}
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for iid in self._tree.selection():
            if iid.startswith(FILE_PREFIX):
                fid = iid[len(FILE_PREFIX):]
                if fid in entries and fid not in seen:
                    seen.add(fid)
                    out.append((fid, entries[fid]["path"]))
            else:
                prefix = iid[len(FOLDER_PREFIX):] + "/"
                for fid, info in entries.items():
                    if info["path"].startswith(prefix) and fid not in seen:
                        seen.add(fid)
                        out.append((fid, info["path"]))
        return out

    def _on_export_selected(self) -> None:
        items = self._selected_export_items()
        if not items:
            messagebox.showinfo("提示", "请先选择要导出的文件或文件夹", parent=self.root)
            return
        folder = filedialog.askdirectory(parent=self.root, title="选择导出目录")
        if not folder:
            return
        out_dir = Path(folder)

        def work():
            exported, failed = 0, []
            for fid, rel in items:
                target = unique_target(out_dir / PurePosixPath(rel))
                try:
                    self.vault.extract_file(fid, target)
                    exported += 1
                except VaultError as exc:
                    failed.append(f"{rel}：{exc}")
            return exported, failed

        def done(result):
            exported, failed = result
            self._set_status(f"已导出 {exported} 个文件（保留目录结构）到 {out_dir}")
            if failed:
                messagebox.showwarning("部分文件导出失败", "\n".join(failed[:10]), parent=self.root)

        self._run_async(work, done, f"正在解密导出 {len(items)} 个文件…")

    def _on_tree_double_click(self, event) -> str:
        iid = self._tree.identify_row(event.y)
        if not iid:
            return "break"
        if iid.startswith(FOLDER_PREFIX):
            self._tree.item(iid, open=not self._tree.item(iid, "open"))
            self._remember_explicit(iid, self._tree.item(iid, "open"))
            return "break"

        fid = iid[len(FILE_PREFIX):]
        self._open_file(fid)
        return "break"

    # ================= 双击打开（明文缓存 + 系统默认程序）=================
    def _purge_stale_workspaces(self) -> None:
        """启动时清理上次运行遗留的明文缓存目录。"""
        shutil.rmtree(WORKSPACE_DIR, ignore_errors=True)

    def _workspace(self) -> Path:
        if self._workspace_dir is None:
            WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
            self._workspace_dir = WORKSPACE_DIR
        return self._workspace_dir

    def _open_file(self, fid: str) -> None:
        """像资源管理器那样双击打开：解密到程序目录的缓存后交给系统默认程序。"""
        info = next((item for item in self.vault.list_files() if item["fid"] == fid), None)
        if info is None:
            return

        record = self._opened.get(fid)
        if record is not None and record["path"].exists():
            self._launch(record["path"], record["rel"])
            return

        target = self._workspace() / PurePosixPath(info["path"])

        def work():
            self.vault.extract_file(fid, target)
            return target

        def done(path):
            stat = Path(path).stat()
            self._opened[fid] = {
                "path": Path(path), "rel": info["path"],
                "size": stat.st_size, "mtime": stat.st_mtime,
            }
            self._launch(Path(path), info["path"])

        self._run_async(work, done, f"正在解密打开 {info['path']}…")

    def _launch(self, path: Path, rel: str) -> None:
        try:
            os.startfile(str(path))
        except OSError as exc:
            messagebox.showerror(
                "无法打开",
                f"未能用默认程序打开 {rel}：\n{exc}\n\n可改用“导出到本地…”手动保存。",
                parent=self.root,
            )
            return
        self._set_status(f"已打开：{rel}（改动将在锁定或退出时自动回存）")

    def _sync_open_files(self) -> tuple[int, list[str]]:
        """把外部程序修改过的临时文件重新加密回存到保险箱。"""
        if not self.vault.is_unlocked or not self._opened:
            return 0, []
        saved, failed = 0, []
        for fid, record in list(self._opened.items()):
            path = record["path"]
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size == record["size"] and stat.st_mtime == record["mtime"]:
                continue
            try:
                self.vault.replace_file(fid, path)
                record["size"] = stat.st_size
                record["mtime"] = stat.st_mtime
                saved += 1
            except VaultError as exc:
                failed.append(f"{record['rel']}：{exc}")
        return saved, failed

    def _cleanup_workspace(self) -> None:
        self._opened.clear()
        if self._workspace_dir is not None:
            shutil.rmtree(self._workspace_dir, ignore_errors=True)
            self._workspace_dir = None

    def _on_open_selected(self) -> None:
        fids = self._selected_file_ids()
        if not fids:
            messagebox.showinfo("提示", "请先选择要打开的文件（文件夹无法直接打开）", parent=self.root)
            return
        for fid in fids:
            self._open_file(fid)

    # ================= 删除 / 重命名 / 移动 =================
    def _on_delete(self) -> None:
        fids = self._selected_file_ids()
        folders = self._selected_folder_paths()
        if not fids and not folders:
            messagebox.showinfo("提示", "请先选择要删除的文件或文件夹", parent=self.root)
            return
        labels = [self._tree.item(iid, "text") for iid in self._tree.selection()]
        preview = "\n".join(labels[:8]) + ("\n…" if len(labels) > 8 else "")
        extra = "（文件夹会连同其中所有文件一起删除）" if folders else ""
        if not messagebox.askyesno(
            "确认删除",
            f"将从保险箱中永久删除以下 {len(labels)} 项{extra}，且不可恢复：\n\n{preview}",
            parent=self.root,
        ):
            return

        def work():
            removed = 0
            for rel in folders:
                try:
                    removed += self.vault.remove_folder(rel, secure=True)
                except VaultError:
                    pass
            for fid in fids:
                try:
                    self.vault.remove_file(fid, secure=True)
                    removed += 1
                except VaultError:
                    pass
            return removed

        def done(removed):
            self._refresh()
            self._set_status(f"已删除 {removed} 个文件")

        self._run_async(work, done, "正在删除…")

    def _on_rename(self) -> None:
        fids = self._selected_file_ids()
        folders = self._selected_folder_paths()
        if len(fids) + len(folders) != 1:
            messagebox.showinfo("提示", "请选择单个文件或文件夹后再重命名", parent=self.root)
            return
        if folders:
            rel = folders[0]
            new_name = simpledialog.askstring(
                "重命名文件夹", "新的文件夹名：", initialvalue=name_of(rel), parent=self.root,
            )
            if not new_name:
                return

            def work():
                return self.vault.rename_folder(rel, new_name)

            def done(new_rel):
                self._open_folders.discard(rel)
                self._open_folders.add(new_rel)
                self._refresh()
                self._set_status(f"文件夹已重命名为 {new_rel}")

            self._run_async(work, done, "正在重命名…")
        else:
            fid = fids[0]
            iid = FILE_PREFIX + fid
            new_name = simpledialog.askstring(
                "重命名文件", "新的文件名：", initialvalue=self._tree.item(iid, "text"),
                parent=self.root,
            )
            if not new_name:
                return

            def work():
                return self.vault.rename_file(fid, new_name)

            def done(new_rel):
                self._refresh()
                self._set_status(f"文件已重命名为 {new_rel}")

            self._run_async(work, done, "正在重命名…")

    def _on_move(self) -> None:
        fids = self._selected_file_ids()
        folders = self._selected_folder_paths()
        if not fids and not folders:
            messagebox.showinfo("提示", "请先选择要移动的文件或文件夹", parent=self.root)
            return

        dialog = FolderPickerDialog(self.root, self.vault.list_folders(), self.theme)
        self.root.wait_window(dialog)
        dest = dialog.result
        if dest is None:
            return

        def work():
            moved = self.vault.move_files(fids, dest) if fids else 0
            for rel in folders:
                try:
                    self.vault.move_folder(rel, dest)
                    moved += 1
                except VaultError:
                    pass
            return moved

        def done(moved):
            for rel in folders:
                self._open_folders.discard(rel)
            if dest:
                self._open_folders.add(dest)
            self._refresh()
            self._set_status(f"已移动 {moved} 项到 {dest or '根目录'}")

        self._run_async(work, done, "正在移动…")

    def _on_change_password(self) -> None:
        dialog = PasswordDialog(
            self.root, "修改主密码",
            [("原密码", "old"), ("新密码", "new"), ("确认新密码", "confirm")],
            self.theme,
        )
        self.root.wait_window(dialog)
        data = dialog.result
        if not data:
            return
        if data["new"] != data["confirm"]:
            messagebox.showwarning("提示", "两次输入的新密码不一致", parent=self.root)
            return
        if len(data["new"]) < 8:
            messagebox.showwarning("提示", "新密码至少需要 8 个字符", parent=self.root)
            return

        def work():
            return self.vault.change_password(data["old"], data["new"])

        def done(ok):
            if ok:
                self._set_status("主密码已更新")
                messagebox.showinfo("完成", "主密码已更新。", parent=self.root)
            else:
                messagebox.showerror("失败", "原密码不正确。", parent=self.root)

        self._run_async(work, done, "正在更新主密码…")

    def _on_tree_right_click(self, event) -> None:
        row = self._tree.identify_row(event.y)
        if row and row not in self._tree.selection():
            self._tree.selection_set(row)
        if row:
            self._menu.tk_popup(event.x_root, event.y_root)

    # ================= 树构建 / 状态 =================
    def _remember_open(self, opened: bool) -> None:
        iid = self._tree.focus()
        self._remember_explicit(iid, opened)
        self._update_scrollbar()

    def _remember_explicit(self, iid: str, opened: bool) -> None:
        if not iid.startswith(FOLDER_PREFIX):
            return
        rel = iid[len(FOLDER_PREFIX):]
        if opened:
            self._open_folders.add(rel)
        else:
            self._open_folders.discard(rel)

    # ================= 排序 / 搜索 =================
    def _on_sort(self, column: str) -> None:
        """点击表头：同一列切换升降序，不同列重置为升序。"""
        if self._sort_column == column:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_column = column
            self._sort_desc = False
        self._update_headings()
        self._refresh()

    def _update_headings(self) -> None:
        labels = {"name": ("#0", "名称"), "size": ("size", "大小"), "mtime": ("mtime", "修改时间")}
        for key, (column_id, label) in labels.items():
            mark = ""
            if key == self._sort_column:
                mark = " ▼" if self._sort_desc else " ▲"
            self._tree.heading(column_id, text=label + mark)

    def _on_search_changed(self, _event=None) -> None:
        if self._search_job is not None:
            self.root.after_cancel(self._search_job)
        self._search_job = self.root.after(180, self._apply_search)

    def _apply_search(self) -> None:
        self._search_job = None
        self._refresh()

    def _clear_search(self) -> str:
        if self._search_job is not None:
            self.root.after_cancel(self._search_job)
            self._search_job = None
        self._search_var.set("")
        self._search_entry.focus_set()
        self._refresh()
        return "break"

    def _refresh(self) -> None:
        if not self.vault.is_unlocked:
            return
        selection = set(self._tree.selection())
        self._tree.delete(*self._tree.get_children(""))

        query = self._search_var.get().strip()
        files = self.vault.list_files()
        folders = set(self.vault.list_folders())
        for info in files:
            folders |= set(ancestors_of(info["path"]))

        if query:
            # 关键字匹配文件/文件夹的相对路径，并保留匹配项的上级目录
            needle = query.lower()
            files = [info for info in files if needle in info["path"].lower()]
            matched_folders = {rel for rel in folders if needle in rel.lower()}
            folders = set(matched_folders)
            for info in files:
                folders |= set(ancestors_of(info["path"]))
            for rel in list(folders):
                folders |= set(ancestors_of(rel))
            expanded = set(self._open_folders)
            for info in files:
                expanded |= set(ancestors_of(info["path"]))
            for rel in folders:
                expanded |= set(ancestors_of(rel))
        else:
            self._open_folders &= folders
            expanded = self._open_folders

        # 排序：文件夹始终排在文件前面；大小/时间列对文件夹无意义，保持名称升序
        folder_key = lambda rel: name_of(rel).lower()          # noqa: E731
        folder_desc = self._sort_desc if self._sort_column == "name" else False
        if self._sort_column == "size":
            file_key = lambda info: info["size"]               # noqa: E731
        elif self._sort_column == "mtime":
            file_key = lambda info: info["mtime"]              # noqa: E731
        else:
            file_key = lambda info: name_of(info["path"]).lower()  # noqa: E731

        nodes = {"": ""}
        # 先按层级插入文件夹（父节点先于子节点），同一目录内按当前列排序
        max_depth = max((rel.count("/") for rel in folders), default=0)
        for depth in range(max_depth + 1):
            level = [rel for rel in folders if rel.count("/") == depth]
            level.sort(key=folder_key, reverse=folder_desc)
            for rel in level:
                parent = nodes.get(parent_of(rel), "")
                iid = FOLDER_PREFIX + rel
                self._tree.insert(
                    parent, "end", iid=iid, text=name_of(rel), values=("", ""),
                    image=self._folder_icon, tags=("folder",),
                    open=rel in expanded,
                )
                nodes[rel] = iid
        # 再插文件：全局排序后再按父目录落位，同一目录内即为当前列顺序
        for info in sorted(files, key=file_key, reverse=self._sort_desc):
            parent = nodes.get(parent_of(info["path"]), "")
            self._tree.insert(
                parent, "end", iid=FILE_PREFIX + info["fid"], text=name_of(info["path"]),
                values=(human_size(info["size"]), format_mtime(info["mtime"])),
                image=self._file_icon, tags=("file",),
            )

        for iid in selection:
            if self._tree.exists(iid):
                self._tree.selection_add(iid)
        if query:
            self._set_status(
                f"搜索“{query}”：{len(files)} 个文件 · {len(matched_folders)} 个文件夹"
            )
        else:
            self._set_status(f"保险箱内共 {len(files)} 个文件 · {len(folders)} 个文件夹")
        self._update_scrollbar()
        self._render_crumb()

    def _update_scrollbar(self) -> None:
        """滚动指示条按内容自动显隐。"""
        if hasattr(self, "_vsb"):
            self._vsb.redraw()

    def _set_status(self, text: str) -> None:
        self._status_var.set(text)

    # ================= 自动锁定 =================
    def _bind_activity(self) -> None:
        for sequence in ("<Motion>", "<KeyPress>", "<ButtonPress>", "<MouseWheel>"):
            self.root.bind_all(sequence, self._touch, add="+")

    def _touch(self, _event=None) -> None:
        self._last_activity = time.monotonic()

    def _schedule_tick(self) -> None:
        if self._auto_lock_job:
            self.root.after_cancel(self._auto_lock_job)
        self._auto_lock_job = self.root.after(1000, self._tick)

    def _tick(self) -> None:
        self._auto_lock_job = None
        if not self.vault.is_unlocked:
            return
        limit = self.vault.auto_lock_seconds or DEFAULT_AUTO_LOCK
        remaining = max(0, int(limit - (time.monotonic() - self._last_activity)))
        self._lock_var.set(f"自动锁定 {remaining // 60:02d}:{remaining % 60:02d}")
        self._lock_ratio = remaining / limit if limit else 0.0
        self._draw_lock_bar()
        if remaining <= 0:
            self._on_lock_now()
            return
        self._schedule_tick()

    # ================= 异步任务 =================
    def _run_async(self, work, on_done, status: str) -> None:
        if self._busy:
            return
        self._set_busy(True, status)
        result_queue: queue.Queue = queue.Queue()

        def runner():
            try:
                result_queue.put(("ok", work()))
            except Exception as exc:  # noqa: BLE001 - 统一兜底反馈到界面
                result_queue.put(("err", exc))

        threading.Thread(target=runner, daemon=True).start()

        def poll():
            try:
                kind, payload = result_queue.get_nowait()
            except queue.Empty:
                self.root.after(80, poll)
                return
            if not self._busy:   # 期间已被锁定
                return
            self._set_busy(False, "")
            if kind == "err":
                messagebox.showerror("操作失败", str(payload), parent=self.root)
                self._set_status("操作失败")
            else:
                on_done(payload)

        self.root.after(80, poll)

    def _set_busy(self, busy: bool, status: str) -> None:
        self._busy = busy
        for btn in getattr(self, "_buttons", []):
            btn.set_enabled(not busy)
        self._lock_btn.set_enabled(not busy)
        if busy:
            if status:
                self._set_status(status)
            self._progress.pack(side="left", padx=(self._px(10), 0))
            self._progress.start(12)
        else:
            self._progress.stop()
            self._progress.pack_forget()

    # ================= 收尾 =================
    def _on_close(self) -> None:
        for widget in (getattr(self, "_dial", None), getattr(self, "_lock_btn", None)):
            if widget is not None:
                widget.stop()
        for attr in ("_focus_job", "_titlebar_job", "_theme_watch_job", "_search_job",
                     "_auto_lock_job", "_intro_job"):
            job = getattr(self, attr, None)
            if job:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        if self.vault.is_unlocked:
            self._sync_open_files()
            self.vault.lock()
        self._cleanup_workspace()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    app = VaultApp()
    app.run()


if __name__ == "__main__":
    main()
