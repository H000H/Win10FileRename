"""轻量文件批量改名工具（仅依赖 Python 标准库 + tkinter），输出为 .pyw，双击无黑框运行。

界面适配：
- 创建窗口前声明 Per-Monitor DPI 感知，并按系统 DPI 同步 tk scaling 与像素尺寸，
  2K/4K 高缩放屏幕下文字清晰不发虚；窗口、间距、列宽、行高随 DPI 等比缩放
- 启动时读取 Windows 个性化设置 AppsUseLightTheme 切换明/暗配色，每 5 秒轻量轮询跟随系统
- 主题使用 ttk clam + 两套调色板，Treeview、按钮、输入框、下拉列表统一着色

硬盘读写原则：
- 启动读 1 次 batch_rename.json（脚本同目录），只含规则，不含文件清单/日志/历史
- 选目录或按 F5 时 scandir 一次，名称与创建时间缓存在内存
- 筛选、排序、预览、冲突检测 0 次磁盘 I/O
- 执行时使用两阶段 rename + 内存回滚栈，不改文件内容、不写日志
- 规则变化、保存规则、退出时原子写入配置；序列化内容相同则跳过写盘
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from pathlib import Path

import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, ttk

CONFIG_NAME = "batch_rename.json"
CONFIG_PATH = Path(__file__).resolve().with_name(CONFIG_NAME)
DEFAULT_PATTERN = r"^(?P<prefix>.+?)(?P<num>\d+)$"
INVALID_CHARS = set('\\/:*?"<>|')
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
CASE_FOLD = (lambda s: s.lower()) if (os.name == "nt" or sys.platform == "darwin") else (lambda s: s)
PREVIEW_LIMIT = 3000
SORT_LABELS = {"name": "按文件名称", "ctime": "按创建时间"}
KIND_LABELS = {"number": "数字步进", "alpha": "字母步进", "tail": "原名称末尾 N 位", "fixed": "仅固定文本"}
MODE_LABELS = {"ext": "按扩展名", "regex": "按正则匹配"}

PALETTES = {
    "light": {
        "bg": "#f3f3f3", "field": "#ffffff", "fg": "#1a1a1a", "muted": "#5f5f5f",
        "border": "#c9c9c9", "btn": "#fbfbfb", "btn_hover": "#e8e8e8",
        "heading_bg": "#eaeaea", "heading_fg": "#1a1a1a", "disabled_bg": "#ececec",
        "disabled_fg": "#9c9c9c", "accent": "#0067c0", "accent_hover": "#005a9e",
        "accent_press": "#004d87", "select_bg": "#cce4f7", "select_fg": "#1a1a1a",
        "error": "#c42b1c",
    },
    "dark": {
        "bg": "#202020", "field": "#1a1a1a", "fg": "#f0f0f0", "muted": "#a6a6a6",
        "border": "#3d3d3d", "btn": "#333333", "btn_hover": "#424242",
        "heading_bg": "#2e2e2e", "heading_fg": "#f0f0f0", "disabled_bg": "#282828",
        "disabled_fg": "#6e6e6e", "accent": "#0f6cbd", "accent_hover": "#1a7fd4",
        "accent_press": "#0c5a9e", "select_bg": "#2f5d86", "select_fg": "#ffffff",
        "error": "#ff7b72",
    },
}


@dataclass
class Rule:
    mode: str = "regex"
    ext: str = "txt"
    pattern: str = DEFAULT_PATTERN
    sort: str = "name"
    kind: str = "number"
    prefix: str = ""
    suffix: str = ""
    start: int = 1
    step: int = 1
    width: int = 3
    alpha_start: str = "A"
    tail_len: int = 3
    recursive: bool = False


@dataclass
class Entry:
    path: Path
    rel: str
    stem: str
    ext: str
    ctime: float


@dataclass
class PlanItem:
    src: Path
    dst: Path
    display_src: str
    display_dst: str
    status: str  # "ok" | "跳过" | "冲突: xxx" | "非法: xxx"


def _enable_dpi_awareness() -> None:
    """必须在创建任何 Tk 窗口前调用；按新到旧依次回退。"""
    if os.name != "nt":
        return
    try:
        import ctypes
    except ImportError:
        return
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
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


def _system_dpi() -> int:
    if os.name != "nt":
        return 96
    try:
        import ctypes
        try:
            dpi = int(ctypes.windll.user32.GetDpiForSystem())
            if dpi > 0:
                return dpi
        except Exception:
            pass
        hdc = ctypes.windll.user32.GetDC(0)
        if hdc:
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, hdc)
            if dpi > 0:
                return dpi
    except Exception:
        pass
    return 96


def system_theme() -> str:
    """读取系统应用明暗设置：0=深色，1=浅色；读不到时回退浅色。"""
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if int(value) else "dark"
        except (OSError, ValueError, TypeError):
            pass
    return "light"


def rule_from_dict(data: object) -> Rule:
    """字段白名单 + 类型归一化；非法正则回退默认。"""
    rule = Rule()
    if not isinstance(data, dict):
        return rule
    if isinstance(data.get("rule"), dict):
        data = data["rule"]
    known = {f.name for f in fields(Rule)}
    for key, value in data.items():
        if key not in known:
            continue
        cur = getattr(rule, key)
        try:
            if isinstance(cur, bool):
                setattr(rule, key, bool(value))
            elif isinstance(cur, int):
                setattr(rule, key, int(value))
            elif isinstance(cur, str):
                setattr(rule, key, str(value))
        except (TypeError, ValueError):
            pass
    if rule.mode not in MODE_LABELS:
        rule.mode = "regex"
    if rule.sort not in SORT_LABELS:
        rule.sort = "name"
    if rule.kind not in KIND_LABELS:
        rule.kind = "number"
    try:
        re.compile(rule.pattern)
    except re.error:
        rule.pattern = DEFAULT_PATTERN
    return rule


def serialize_rule(rule: Rule) -> str:
    return json.dumps(
        {"version": 1, "rule": asdict(rule)},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    )


def load_config(path: Path = CONFIG_PATH) -> Rule:
    try:
        with path.open("r", encoding="utf-8") as f:
            return rule_from_dict(json.load(f))
    except (OSError, ValueError):
        return Rule()


def save_config(rule: Rule, path: Path = CONFIG_PATH, last_serialized: str | None = None) -> str:
    """仅在内容变化时原子写入单个紧凑 JSON，不产生备份或日志。"""
    data = serialize_rule(rule)
    if data == last_serialized and path.exists():
        return data
    fd, tmp = tempfile.mkstemp(prefix=".br_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return data


def created_time(st: os.stat_result) -> float:
    return st.st_birthtime if hasattr(st, "st_birthtime") else st.st_ctime


def scan_dir(root: Path, recursive: bool) -> tuple[list[Entry], dict[Path, set[str]]]:
    """一次遍历取文件条目及各目录下已有名称（含子目录名），缓存到内存。"""
    entries: list[Entry] = []
    dir_names: dict[Path, set[str]] = {}

    if recursive:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            d = Path(dirpath)
            dir_names[d] = set(dirnames) | set(filenames)
            for fn in filenames:
                p = d / fn
                try:
                    st = p.stat(follow_symlinks=False)
                except OSError:
                    continue
                stem, ext = os.path.splitext(fn)
                entries.append(Entry(p, p.relative_to(root).as_posix(), stem, ext, created_time(st)))
    else:
        with os.scandir(root) as it:
            names = set()
            for e in it:
                names.add(e.name)
                if not e.is_file(follow_symlinks=False):
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                stem, ext = os.path.splitext(e.name)
                entries.append(Entry(Path(e.path), e.name, stem, ext, created_time(st)))
            dir_names[root] = names
    return entries, dir_names


def matched_entries(entries: list[Entry], rule: Rule, pattern: str) -> tuple[list[Entry], str | None]:
    """筛选 + 排序，纯内存操作。"""
    if rule.mode == "ext":
        allowed = {s.strip().lstrip("*").lstrip(".").lower() for s in rule.ext.split(",") if s.strip()}
        picked = [e for e in entries if e.ext.lstrip(".").lower() in allowed]
    else:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return [], str(exc)
        picked = [e for e in entries if rx.search(e.stem)]
    if rule.sort == "ctime":
        picked.sort(key=lambda e: (e.ctime, e.rel.lower(), e.rel))
    else:
        picked.sort(key=lambda e: (e.rel.lower(), e.rel))
    return picked, None


def alpha_index(text: str) -> int:
    """A/a -> 0, Z/z -> 25, AA -> 26。"""
    idx = 0
    for ch in text.strip().upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
        else:
            break
    return max(0, idx - 1) if idx else 0


def index_alpha(num: int, lower: bool = False) -> str:
    num = max(0, num) + 1
    chars = []
    while num:
        num, rem = divmod(num - 1, 26)
        chars.append(chr(ord("a" if lower else "A") + rem))
    return "".join(reversed(chars))


def validate_name(name: str) -> str | None:
    if not name or name in (".", ".."):
        return "名称为空"
    if len(name) > 255:
        return "名称过长"
    if any(ch in INVALID_CHARS or ord(ch) < 32 for ch in name):
        return "含非法字符"
    if os.name == "nt" and name.split(".")[0].upper() in RESERVED_NAMES:
        return "系统保留名"
    return None


def build_plan(root: Path, entries: list[Entry], dir_names: dict[Path, set[str]],
               rule: Rule, pattern: str) -> tuple[list[PlanItem], str | None]:
    """生成完整的新旧名映射并做全量冲突检测，纯内存。"""
    picked, err = matched_entries(entries, rule, pattern)
    if err:
        return [], err

    rx = None
    if rule.mode == "regex":
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            return [], str(exc)

    def display(p: Path) -> str:
        return p.name if p.parent == root else p.relative_to(root).as_posix()

    def token_for(item: Entry, idx: int, g1: str) -> str:
        if rule.kind == "number":
            return str(rule.start + idx * rule.step).zfill(rule.width) if rule.width > 0 else str(rule.start + idx * rule.step)
        if rule.kind == "alpha":
            lower = bool(rule.alpha_start) and rule.alpha_start.strip()[0].islower()
            letters = index_alpha(alpha_index(rule.alpha_start) + idx * rule.step, lower)
            pad = "a" if lower else "A"
            return letters.rjust(rule.width, pad) if rule.width > len(letters) else letters
        if rule.kind == "tail":
            return item.stem[-rule.tail_len:] if rule.tail_len > 0 else ""
        return ""

    # 第一遍：生成目标名，标记非法项与无变化项
    plan: list[PlanItem] = []
    active_by_dir: dict[Path, list[PlanItem]] = defaultdict(list)
    for idx, item in enumerate(picked):
        g1 = ""
        if rx is not None:
            m = rx.search(item.stem)
            if m and m.lastindex and m.lastindex >= 1:
                g1 = m.group(1) or ""
        head = rule.prefix.replace("{name}", item.stem).replace("{1}", g1)
        tail = rule.suffix.replace("{name}", item.stem).replace("{1}", g1)
        new_name = head + token_for(item, idx, g1) + tail + item.ext
        dst = item.path.with_name(new_name)
        reason = validate_name(new_name)
        p = PlanItem(item.path, dst, display(item.path), display(dst),
                     f"非法: {reason}" if reason else ("跳过" if dst == item.path else "ok"))
        plan.append(p)
        if p.status == "ok":
            active_by_dir[item.path.parent].append(p)

    # 第二遍：目录内冲突检测（目标互相撞名 / 撞到未参与改名的文件或子目录）
    for d, items in active_by_dir.items():
        untouched = {CASE_FOLD(n) for n in dir_names.get(d, set()) - {p.src.name for p in items}}
        seen: dict[str, PlanItem] = {}
        for p in items:
            key = CASE_FOLD(p.dst.name)
            if key in untouched:
                p.status = "冲突: 目标已存在"
            elif key in seen:
                p.status = "冲突: 目标重复"
                seen[key].status = "冲突: 目标重复"
            else:
                seen[key] = p
    return plan, None


def execute_plan(root: Path, dir_names: dict[Path, set[str]], plan: list[PlanItem]) -> tuple[int, str]:
    """两阶段改名：源 -> 唯一临时名 -> 目标；异常时沿内存栈逆序回滚。"""
    if any(p.status not in ("ok", "跳过") for p in plan):
        return 0, "存在冲突或非法名称，未执行"
    active = [p for p in plan if p.status == "ok"]
    if not active:
        return 0, "没有需要改名的文件"

    existing = {d: {CASE_FOLD(n) for n in names} for d, names in dir_names.items()}
    reserved: dict[Path, set[str]] = defaultdict(set)
    for p in active:
        reserved[p.src.parent].add(CASE_FOLD(p.dst.name))

    token = uuid.uuid4().hex[:8]
    steps: list[tuple[Path, Path, Path]] = []
    for i, p in enumerate(active):
        d = p.src.parent
        used = existing.get(d, set()) | reserved[d]
        n = 0
        while True:
            tmp_name = f"__br_tmp_{token}_{i}_{n}__"
            if CASE_FOLD(tmp_name) not in used:
                break
            n += 1
        used.add(CASE_FOLD(tmp_name))
        steps.append((p.src, d / tmp_name, p.dst))

    done: list[tuple[Path, Path]] = []
    try:
        for src, tmp, _ in steps:
            os.rename(src, tmp)
            done.append((src, tmp))
        for _, tmp, dst in steps:
            os.rename(tmp, dst)
            done.append((tmp, dst))
    except OSError as exc:
        rollback_errors = []
        for a, b in reversed(done):
            try:
                os.rename(b, a)
            except OSError as rb:
                rollback_errors.append(str(rb))
        tail = f"；回滚有 {len(rollback_errors)} 处失败" if rollback_errors else "；已完整回滚"
        return 0, f"执行失败：{exc}{tail}"
    return len(active), f"完成 {len(active)} 个文件改名"


class App(tk.Tk):
    def __init__(self) -> None:
        _enable_dpi_awareness()
        self.dpi = _system_dpi() if os.name == "nt" else 96
        self.scale = self.dpi / 96.0
        super().__init__()
        if os.name == "nt":
            self.tk.call("tk", "scaling", self.dpi / 72.0)
        self._setup_fonts()
        self.theme = system_theme()
        self._theme_job: str | None = None

        self.title("文件批量改名工具")
        self.geometry(f"{self.px(980)}x{self.px(640)}")
        self.minsize(self.px(860), self.px(540))

        self.rule = load_config()
        self.last_saved = serialize_rule(self.rule)
        self.entries: list[Entry] = []
        self.dir_names: dict[Path, set[str]] = {}
        self.plan: list[PlanItem] = []
        self._preview_job: str | None = None
        self._vars: dict[str, tk.StringVar] = {}
        self._bool_vars: dict[str, tk.BooleanVar] = {}
        self._param_widgets: list[tk.Widget] = []

        self._apply_theme(self.theme)
        self._build_ui()
        self._apply_rule(self.rule)
        self.dir_var.set(str(CONFIG_PATH.parent))
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.bind("<F5>", lambda _e: self.rescan())
        self.bind("<Control-Return>", lambda _e: self.run_rename())
        self.rescan()
        self.update_idletasks()
        self._apply_theme(self.theme)  # 控件就绪后补着色（下拉列表、错误标签、标题栏）
        self._theme_job = self.after(5000, self._poll_theme)

    # ---------- 高 DPI 与主题 ----------

    def px(self, value: float) -> int:
        return max(1, int(round(value * self.scale)))

    def _setup_fonts(self) -> None:
        families = set(tkfont.families(self))
        family = "Microsoft YaHei UI" if "Microsoft YaHei UI" in families else None
        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
                     "TkIconFont", "TkTooltipFont"):
            try:
                f = tkfont.nametofont(name)
            except tk.TclError:
                continue
            if family:
                f.configure(family=family, size=10)
        try:
            tkfont.nametofont("TkHeadingFont").configure(weight="bold")
        except tk.TclError:
            pass
        self._font = tkfont.nametofont("TkDefaultFont")

    def _set_titlebar_dark(self, dark: bool) -> None:
        if os.name != "nt":
            return
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(self.winfo_id())
            value = ctypes.c_int(1 if dark else 0)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(value), ctypes.sizeof(value))
        except Exception:
            pass

    def _apply_theme(self, theme: str) -> None:
        self.theme = theme
        c = PALETTES[theme]
        s = ttk.Style(self)
        s.theme_use("clam")
        self.configure(bg=c["bg"])
        s.configure(".", background=c["bg"], foreground=c["fg"], bordercolor=c["border"],
                    lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["bg"],
                    selectbackground=c["select_bg"], selectforeground=c["select_fg"],
                    fieldbackground=c["field"], font=self._font, focuscolor=c["accent"])
        s.configure("TFrame", background=c["bg"])
        s.configure("TLabel", background=c["bg"], foreground=c["fg"])
        s.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"])
        s.configure("Error.TLabel", background=c["bg"], foreground=c["error"])
        s.configure("TLabelframe", background=c["bg"], foreground=c["fg"], bordercolor=c["border"])
        s.configure("TLabelframe.Label", background=c["bg"], foreground=c["fg"])
        s.configure("TCheckbutton", background=c["bg"], foreground=c["fg"],
                    indicatorbackground=c["field"], indicatorforeground=c["fg"])
        s.map("TCheckbutton", background=[("active", c["bg"])],
              foreground=[("disabled", c["disabled_fg"])],
              indicatorbackground=[("selected", c["accent"])])
        s.configure("TRadiobutton", background=c["bg"], foreground=c["fg"],
                    indicatorbackground=c["field"], indicatorforeground=c["fg"])
        s.map("TRadiobutton", background=[("active", c["bg"])],
              foreground=[("disabled", c["disabled_fg"])],
              indicatorbackground=[("selected", c["accent"])])
        s.configure("TEntry", fieldbackground=c["field"], foreground=c["fg"], insertcolor=c["fg"],
                    bordercolor=c["border"], lightcolor=c["border"], darkcolor=c["border"],
                    padding=self.px(4))
        s.map("TEntry", fieldbackground=[("disabled", c["disabled_bg"])],
              foreground=[("disabled", c["disabled_fg"])],
              bordercolor=[("focus", c["accent"])])
        s.configure("TCombobox", fieldbackground=c["field"], background=c["btn"], foreground=c["fg"],
                    arrowcolor=c["fg"], bordercolor=c["border"], lightcolor=c["border"],
                    darkcolor=c["border"], padding=self.px(4))
        s.map("TCombobox",
              fieldbackground=[("readonly", c["field"]), ("disabled", c["disabled_bg"])],
              foreground=[("readonly", c["fg"]), ("disabled", c["disabled_fg"])],
              background=[("active", c["btn_hover"]), ("readonly", c["btn"]), ("disabled", c["disabled_bg"])],
              arrowcolor=[("disabled", c["disabled_fg"])],
              selectbackground=[("readonly", c["field"])], selectforeground=[("readonly", c["fg"])])
        s.configure("TButton", background=c["btn"], foreground=c["fg"], bordercolor=c["border"],
                    lightcolor=c["btn"], darkcolor=c["btn"], padding=(self.px(10), self.px(4)))
        s.map("TButton",
              background=[("disabled", c["disabled_bg"]), ("pressed", c["btn_hover"]), ("active", c["btn_hover"])],
              foreground=[("disabled", c["disabled_fg"])],
              bordercolor=[("active", c["border"])])
        s.configure("Accent.TButton", background=c["accent"], foreground="#ffffff",
                    bordercolor=c["accent"], lightcolor=c["accent"], darkcolor=c["accent"])
        s.map("Accent.TButton",
              background=[("disabled", c["disabled_bg"]), ("pressed", c["accent_press"]), ("active", c["accent_hover"])],
              foreground=[("disabled", c["disabled_fg"]), ("!disabled", "#ffffff")],
              bordercolor=[("disabled", c["disabled_bg"]), ("!disabled", c["accent"])])
        s.configure("Treeview", background=c["field"], fieldbackground=c["field"], foreground=c["fg"],
                    bordercolor=c["border"], rowheight=int(self._font.metrics("linespace") * 1.55),
                    font=self._font)
        s.map("Treeview", background=[("selected", c["select_bg"])], foreground=[("selected", c["select_fg"])])
        s.configure("Treeview.Heading", background=c["heading_bg"], foreground=c["heading_fg"],
                    bordercolor=c["border"], relief="flat", padding=(self.px(6), self.px(4)))
        s.map("Treeview.Heading", background=[("active", c["btn_hover"])])
        s.configure("Vertical.TScrollbar", background=c["btn"], troughcolor=c["bg"], bordercolor=c["bg"],
                    lightcolor=c["btn"], darkcolor=c["btn"], arrowcolor=c["fg"])
        s.map("Vertical.TScrollbar", background=[("active", c["btn_hover"])])

        # Combobox 下拉列表是原生 tk listbox，只能用 option 数据库着色
        self.option_add("*TCombobox*Listbox.background", c["field"])
        self.option_add("*TCombobox*Listbox.foreground", c["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        for cb in (getattr(self, "sort_cb", None), getattr(self, "kind_cb", None)):
            if cb is None:
                continue
            try:
                pop = self.tk.eval(f"ttk::combobox::PopdownWindow {cb}")
                self.tk.eval(
                    f"{pop}.f.l configure -background {{{c['field']}}} -foreground {{{c['fg']}}} "
                    f"-selectbackground {{{c['accent']}}} -selectforeground {{#ffffff}}")
            except tk.TclError:
                pass
        if hasattr(self, "tree"):
            self.tree.tag_configure("err", foreground=c["error"])
        if hasattr(self, "status"):
            self._set_titlebar_dark(theme == "dark")

    def _poll_theme(self) -> None:
        self._theme_job = None
        try:
            if not self.winfo_exists():
                return
            current = system_theme()
            if current != self.theme:
                self._apply_theme(current)
        except tk.TclError:
            return
        self._theme_job = self.after(5000, self._poll_theme)

    # ---------- 变量与界面 ----------

    def _var(self, key: str) -> tk.StringVar:
        if key not in self._vars:
            self._vars[key] = tk.StringVar()
            self._vars[key].trace_add("write", lambda *_a: self.schedule_preview())
        return self._vars[key]

    def _bvar(self, key: str) -> tk.BooleanVar:
        if key not in self._bool_vars:
            self._bool_vars[key] = tk.BooleanVar(value=False)
            self._bool_vars[key].trace_add("write", lambda *_a: self.schedule_preview())
        return self._bool_vars[key]

    def _build_ui(self) -> None:
        px = self.px
        root = ttk.Frame(self, padding=px(10))
        root.pack(fill="both", expand=True)
        root.columnconfigure(1, weight=1)
        root.rowconfigure(1, weight=1)

        # 顶部：目录与递归开关
        top = ttk.Frame(root)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, px(8)))
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="目标文件夹").grid(row=0, column=0, padx=(0, px(6)))
        self.dir_var = tk.StringVar()
        ttk.Entry(top, textvariable=self.dir_var).grid(row=0, column=1, sticky="ew", padx=(0, px(6)))
        ttk.Button(top, text="浏览...", command=self.pick_dir).grid(row=0, column=2, padx=(0, px(10)))
        self.recursive_cb = ttk.Checkbutton(top, text="包含子文件夹", variable=self._bvar("recursive"))
        self.recursive_cb.grid(row=0, column=3, padx=(0, px(6)))
        ttk.Button(top, text="重新扫描 (F5)", command=self.rescan).grid(row=0, column=4)
        self._bvar("recursive").trace_add("write", lambda *_a: self.rescan())

        # 左侧：筛选与规则
        left = ttk.Frame(root, padding=(0, 0, px(10), 0))
        left.grid(row=1, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)

        filt = ttk.LabelFrame(left, text="1. 筛选文件", padding=px(8))
        filt.pack(fill="x", pady=(0, px(8)))
        filt.columnconfigure(1, weight=1)
        for col, (key, label) in enumerate(MODE_LABELS.items()):
            ttk.Radiobutton(filt, text=label, value=key, variable=self._var("mode")).grid(
                row=0, column=col, sticky="w", padx=(0, px(12)))
        ttk.Label(filt, text="扩展名（逗号分隔）").grid(row=1, column=0, sticky="w", pady=(px(6), 0))
        self.ext_entry = ttk.Entry(filt, textvariable=self._var("ext"))
        self.ext_entry.grid(row=1, column=1, columnspan=2, sticky="ew", pady=(px(6), 0))
        ttk.Label(filt, text="正则（匹配文件名主干）").grid(row=2, column=0, columnspan=3, sticky="w", pady=(px(8), 0))
        self.pattern_entry = ttk.Entry(filt, textvariable=self._var("pattern"))
        self.pattern_entry.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(px(2), 0))
        ttk.Button(filt, text="恢复默认正则", command=lambda: self._var("pattern").set(DEFAULT_PATTERN)).grid(
            row=4, column=2, sticky="e", pady=(px(4), 0))
        self.regex_hint = ttk.Label(filt, text="", style="Error.TLabel")
        self.regex_hint.grid(row=5, column=0, columnspan=3, sticky="w", pady=(px(2), 0))
        self._var("mode").trace_add("write", lambda *_a: self._sync_mode_ui())
        self._sync_mode_ui()

        order = ttk.LabelFrame(left, text="2. 排序与命名规则", padding=px(8))
        order.pack(fill="x")
        order.columnconfigure(1, weight=1)
        ttk.Label(order, text="排序顺序").grid(row=0, column=0, sticky="w", pady=(0, px(6)))
        self.sort_cb = ttk.Combobox(order, values=list(SORT_LABELS.values()), state="readonly", width=22)
        self.sort_cb.grid(row=0, column=1, sticky="ew", pady=(0, px(6)))
        self.sort_cb.bind("<<ComboboxSelected>>", lambda _e: self.schedule_preview())

        ttk.Label(order, text="命名方式").grid(row=1, column=0, sticky="w", pady=(0, px(6)))
        self.kind_cb = ttk.Combobox(order, values=list(KIND_LABELS.values()), state="readonly", width=22)
        self.kind_cb.grid(row=1, column=1, sticky="ew", pady=(0, px(6)))
        self.kind_cb.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_params())

        ttk.Label(order, text="前缀模板").grid(row=2, column=0, sticky="w", pady=(0, px(4)))
        ttk.Entry(order, textvariable=self._var("prefix")).grid(row=2, column=1, sticky="ew", pady=(0, px(4)))
        ttk.Label(order, text="后缀文本").grid(row=3, column=0, sticky="w", pady=(0, px(6)))
        ttk.Entry(order, textvariable=self._var("suffix")).grid(row=3, column=1, sticky="ew", pady=(0, px(6)))

        self.param_frame = ttk.Frame(order)
        self.param_frame.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.param_frame.columnconfigure(1, weight=1)
        self.param_frame.columnconfigure(3, weight=1)
        ttk.Label(order, text="{name}=原主干，{1}=正则第 1 组；保留原扩展名",
                  style="Muted.TLabel").grid(row=5, column=0, columnspan=2, sticky="w", pady=(px(6), 0))
        self._rebuild_params()

        # 右侧：预览
        right = ttk.LabelFrame(root, text="3. 改名预览", padding=px(8))
        right.grid(row=1, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        self.tree = ttk.Treeview(right, columns=("no", "src", "dst", "status"), show="headings", height=20)
        for col, text, width in (("no", "#", px(42)), ("src", "原文件名", px(250)),
                                 ("dst", "新文件名", px(250)), ("status", "状态", px(130))):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w")
        sb = ttk.Scrollbar(right, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.summary = ttk.Label(right, text="")
        self.summary.grid(row=1, column=0, sticky="w", pady=(px(6), 0))

        # 底部：操作与状态栏
        bottom = ttk.Frame(root)
        bottom.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(px(8), 0))
        ttk.Button(bottom, text="刷新预览", command=self.refresh_preview).pack(side="left", padx=(0, px(6)))
        self.run_btn = ttk.Button(bottom, text="执行改名", style="Accent.TButton", command=self.run_rename)
        self.run_btn.pack(side="left", padx=(0, px(6)))
        ttk.Button(bottom, text="保存规则...", command=self.save_rule).pack(side="left", padx=(0, px(6)))
        ttk.Button(bottom, text="导入规则...", command=self.import_rule).pack(side="left", padx=(0, px(6)))
        ttk.Button(bottom, text="恢复默认规则", command=self.reset_rules).pack(side="left")
        self.status = ttk.Label(root, text="就绪")
        self.status.grid(row=3, column=0, columnspan=2, sticky="w", pady=(px(6), 0))

    def _sync_mode_ui(self) -> None:
        is_regex = self._var("mode").get() == "regex"
        self.ext_entry.state(["!disabled" if not is_regex else "disabled"])
        self.pattern_entry.state(["!disabled" if is_regex else "disabled"])

    def _rebuild_params(self) -> None:
        for w in self._param_widgets:
            w.destroy()
        self._param_widgets = []
        kind = self._param_inv(self.kind_cb.get())
        specs: list[tuple[str, str, str]] = []
        if kind == "number":
            specs = [("start", "起始数字", "5"), ("step", "步长", "5"), ("width", "补零位数", "5")]
        elif kind == "alpha":
            specs = [("alpha_start", "起始字母", "8"), ("step", "步长", "5"), ("width", "字母宽度", "5")]
        elif kind == "tail":
            specs = [("tail_len", "末尾位数", "8")]
        for row, (key, label, width) in enumerate(specs):
            lbl = ttk.Label(self.param_frame, text=label)
            ent = ttk.Entry(self.param_frame, textvariable=self._var(key), width=int(width))
            lbl.grid(row=row, column=0, sticky="w", pady=self.px(2))
            ent.grid(row=row, column=1, sticky="w", pady=self.px(2), padx=(self.px(6), 0))
            self._param_widgets.extend((lbl, ent))
        self.schedule_preview()

    @staticmethod
    def _param_inv(label: str) -> str:
        return next((k for k, v in KIND_LABELS.items() if v == label), "number")

    @staticmethod
    def _sort_inv(label: str) -> str:
        return next((k for k, v in SORT_LABELS.items() if v == label), "name")

    def _apply_rule(self, rule: Rule) -> None:
        for f in fields(Rule):
            if f.name == "recursive":
                self._bvar("recursive").set(rule.recursive)
            else:
                self._var(f.name).set(str(getattr(rule, f.name)))
        self.sort_cb.set(SORT_LABELS.get(rule.sort, "按文件名称"))
        self.kind_cb.set(KIND_LABELS.get(rule.kind, "数字步进"))
        self._rebuild_params()

    def collect_rule(self) -> Rule:
        data = {f.name: self._var(f.name).get() for f in fields(Rule) if f.name != "recursive"}
        data["recursive"] = self._bvar("recursive").get()
        data["sort"] = self._sort_inv(self.sort_cb.get())
        data["kind"] = self._param_inv(self.kind_cb.get())
        return rule_from_dict(data)

    def schedule_preview(self) -> None:
        if self._preview_job is not None:
            self.after_cancel(self._preview_job)
        self._preview_job = self.after(120, self.refresh_preview)

    def pick_dir(self) -> None:
        path = filedialog.askdirectory(initialdir=self.dir_var.get() or None)
        if path:
            self.dir_var.set(path)
            self.rescan()

    def rescan(self) -> None:
        root = Path(self.dir_var.get().strip())
        self.entries, self.dir_names = [], {}
        if not root.is_dir():
            self.status.config(text="目录不存在，请重新选择")
            self.refresh_preview()
            return
        try:
            self.entries, self.dir_names = scan_dir(root, self._bvar("recursive").get())
            self.status.config(text=f"已扫描 {len(self.entries)} 个文件")
        except OSError as exc:
            self.status.config(text=f"扫描失败：{exc}")
        self.refresh_preview()

    def refresh_preview(self) -> None:
        self._preview_job = None
        rule = self.collect_rule()
        pattern = self._var("pattern").get()
        self.regex_hint.config(text="" if rule.mode != "regex" else
                               ("" if self._valid_regex(pattern) else "正则表达式无效"))
        root = Path(self.dir_var.get().strip())
        if not root.is_dir():
            self.plan = []
        else:
            self.plan, err = build_plan(root, self.entries, self.dir_names, rule, pattern)
            if err:
                self.status.config(text=f"正则错误：{err}")
                self.plan = []
        self.tree.delete(*self.tree.get_children())
        ok = conflicts = skipped = 0
        for i, p in enumerate(self.plan, 1):
            if p.status == "ok":
                ok += 1
            elif p.status == "跳过":
                skipped += 1
            else:
                conflicts += 1
            if i <= PREVIEW_LIMIT:
                tags = ("err",) if p.status not in ("ok", "跳过") else ()
                self.tree.insert("", "end", values=(i, p.display_src, p.display_dst, p.status), tags=tags)
        self.summary.config(text=f"匹配 {len(self.plan)} 项：待改名 {ok}，跳过 {skipped}，冲突/非法 {conflicts}"
                                 + (f"（仅显示前 {PREVIEW_LIMIT} 项）" if len(self.plan) > PREVIEW_LIMIT else ""))
        self.run_btn.state(["!disabled" if ok and not conflicts else "disabled"])

    @staticmethod
    def _valid_regex(pattern: str) -> bool:
        try:
            re.compile(pattern)
            return True
        except re.error:
            return False

    def run_rename(self) -> None:
        root = Path(self.dir_var.get().strip())
        if not root.is_dir():
            return
        count, msg = execute_plan(root, self.dir_names, self.plan)
        self.status.config(text=msg)
        if count:
            self.last_saved = save_config(self.collect_rule(), CONFIG_PATH, self.last_saved)
            self.rescan()
        else:
            if "执行失败" in msg:
                self.rescan()
            messagebox.showwarning("未执行", msg)

    def save_rule(self) -> None:
        path = filedialog.asksaveasfilename(
            title="保存当前规则", initialdir=str(CONFIG_PATH.parent),
            initialfile="batch_rename.json", defaultextension=".json",
            filetypes=[("规则 JSON", "*.json")])
        if path:
            try:
                save_config(self.collect_rule(), Path(path))
                self.status.config(text=f"规则已保存到 {path}")
            except OSError as exc:
                messagebox.showerror("保存失败", str(exc))

    def import_rule(self) -> None:
        path = filedialog.askopenfilename(
            title="导入规则", initialdir=str(CONFIG_PATH.parent),
            filetypes=[("规则 JSON", "*.json")])
        if path:
            try:
                with Path(path).open("r", encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError) as exc:
                messagebox.showerror("导入失败", str(exc))
                return
            old_recursive = self._bvar("recursive").get()
            self._apply_rule(rule_from_dict(data))
            if old_recursive != self._bvar("recursive").get():
                self.rescan()
            self.status.config(text=f"已导入规则：{path}")

    def reset_rules(self) -> None:
        old_recursive = self._bvar("recursive").get()
        self._apply_rule(Rule())
        if old_recursive:
            self.rescan()
        self.status.config(text="已恢复默认规则")

    def _on_close(self) -> None:
        if self._theme_job is not None:
            try:
                self.after_cancel(self._theme_job)
            except tk.TclError:
                pass
            self._theme_job = None
        rule = self.collect_rule()
        if serialize_rule(rule) != self.last_saved:
            try:
                self.last_saved = save_config(rule, CONFIG_PATH, self.last_saved)
            except OSError:
                pass
        self.destroy()


def main() -> None:
    App().mainloop()


if __name__ == "__main__":
    main()
