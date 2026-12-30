"""
微信 PC 端（4.1.x）消息发送 —— 无需开启“讲述人”模式。

原理：
    微信 4.x 基于 Qt。在有 UI Automation 客户端查询时，Qt 会自动开启无障碍接口，
    因此不需要讲述人就能读到控件树（已在 4.1.9.57 上验证）。

发送流程（每一步都有校验，校验不通过立即取消，绝不“盲发”）：
    1. 用 Win32 API 找到微信主窗口并切到前台；
    2. 点击左上角搜索框，输入名称，只点击名称【完全一致】的搜索结果（search_item_<名称>）；
    3. 校验聊天标题 current_chat_name_label 和输入框 chat_input_field 都属于目标；
    4. 确认键盘焦点在消息输入框内，粘贴内容；按发送键前再次校验聊天标题；
    5. 发送后读取消息列表最后一条，确认内容已出现。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import random
import re
import struct
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

import uiautomation as auto

auto.SetGlobalSearchTimeout(2.0)
log = logging.getLogger("wechat")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

# ---------------------------------------------------------------------------
# Win32 函数原型（64 位下必须声明，否则句柄/指针会被截断）
# ---------------------------------------------------------------------------
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetWindowTextLengthW.argtypes = [wt.HWND]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
user32.IsWindowVisible.argtypes = [wt.HWND]
user32.IsIconic.argtypes = [wt.HWND]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.GetForegroundWindow.restype = wt.HWND
user32.BringWindowToTop.argtypes = [wt.HWND]
user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
user32.MapVirtualKeyW.argtypes = [wt.UINT, wt.UINT]
user32.MapVirtualKeyW.restype = wt.UINT
user32.keybd_event.argtypes = [wt.BYTE, wt.BYTE, wt.DWORD, ctypes.c_size_t]
user32.OpenClipboard.argtypes = [wt.HWND]
user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
user32.SetClipboardData.restype = wt.HANDLE
user32.GetClipboardData.argtypes = [wt.UINT]
user32.GetClipboardData.restype = wt.HANDLE
user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
user32.OpenInputDesktop.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
user32.OpenInputDesktop.restype = wt.HANDLE
user32.SwitchDesktop.argtypes = [wt.HANDLE]
user32.CloseDesktop.argtypes = [wt.HANDLE]

kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wt.HGLOBAL
kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
kernel32.GlobalFree.restype = wt.HGLOBAL
kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
kernel32.SetThreadExecutionState.restype = wt.DWORD


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
kernel32.GetTickCount.restype = wt.DWORD

SW_SHOW, SW_RESTORE = 5, 9
KEYEVENTF_KEYUP = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GMEM_MOVEABLE = 0x0002
CF_UNICODETEXT, CF_HDROP = 13, 15
ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002

WECHAT_PROCESSES = {"weixin.exe", "wechat.exe"}
WECHAT_TITLES = {"微信", "weixin", "wechat"}
SEARCH_BOX_NAMES = {"搜索", "Search", "搜尋"}

VK = {
    "ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
    "enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
    "backspace": 0x08, "delete": 0x2E, "space": 0x20,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}


class WeChatError(RuntimeError):
    pass


class PreSendCancelled(WeChatError):
    """准点发送前的等待阶段被取消（尚未投递发送键）。"""
    pass


def fmt_ms(dt: datetime) -> str:
    return dt.isoformat(sep=" ", timespec="milliseconds")


def wait_until(target: datetime, guard: Optional[Callable[[], None]] = None) -> None:
    """精准等待至 target，期间定期调用 guard；最后 ~30ms 短轮询以避开 Windows 15.6ms 定时器粒度。"""
    while True:
        if guard is not None:
            guard()
        rem = (target - datetime.now()).total_seconds()
        if rem <= 0:
            return
        if rem > 0.25:
            time.sleep(min(0.2, rem - 0.2))
        elif rem > 0.035:
            time.sleep(rem - 0.03)
        else:
            while datetime.now() < target:
                time.sleep(0)
            return


# ---------------------------------------------------------------------------
# 键盘
# ---------------------------------------------------------------------------
def _vk(key: str) -> int:
    key = key.strip().lower()
    if key in VK:
        return VK[key]
    if len(key) == 1 and key.isalnum():
        return ord(key.upper())
    if re.fullmatch(r"f([1-9]|1[0-2])", key):
        return 0x70 + int(key[1:]) - 1
    raise ValueError(f"无法识别的按键：{key}")


def press(*keys: str, hold: float = 0.03) -> None:
    """按下组合键，例如 press('ctrl', 'v')。"""
    vks = [_vk(k) for k in keys]
    for vk in vks:
        user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), 0, 0)
        time.sleep(hold)
    for vk in reversed(vks):
        user32.keybd_event(vk, user32.MapVirtualKeyW(vk, 0), KEYEVENTF_KEYUP, 0)
        time.sleep(hold)


def press_combo(combo: str) -> None:
    press(*combo.split("+"))


# ---------------------------------------------------------------------------
# 剪贴板
# ---------------------------------------------------------------------------
class Clipboard:
    @staticmethod
    def _open(retries: int = 20) -> None:
        for _ in range(retries):
            if user32.OpenClipboard(None):
                return
            time.sleep(0.05)
        raise WeChatError("无法打开剪贴板（可能被其他程序占用）")

    @classmethod
    def _set(cls, fmt: int, data: bytes) -> None:
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            raise WeChatError("GlobalAlloc 失败")
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(handle)
        cls._open()
        try:
            user32.EmptyClipboard()
            if not user32.SetClipboardData(fmt, handle):
                kernel32.GlobalFree(handle)
                raise WeChatError("写入剪贴板失败")
        finally:
            user32.CloseClipboard()

    @classmethod
    def set_text(cls, text: str) -> None:
        cls._set(CF_UNICODETEXT, text.encode("utf-16-le") + b"\x00\x00")

    @classmethod
    def set_files(cls, paths: Sequence[str]) -> None:
        """以 CF_HDROP 格式写入文件列表，效果等同于在资源管理器中“复制”文件。"""
        abs_paths = []
        for p in paths:
            ap = os.path.abspath(os.path.expandvars(os.path.expanduser(p)))
            if not os.path.exists(ap):
                raise WeChatError(f"文件不存在：{ap}")
            abs_paths.append(ap)
        file_list = ("\0".join(abs_paths) + "\0\0").encode("utf-16-le")
        header = struct.pack("<IiiII", 20, 0, 0, 0, 1)  # DROPFILES，fWide=1
        cls._set(CF_HDROP, header + file_list)

    @classmethod
    def get_text(cls) -> Optional[str]:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        try:
            cls._open()
        except WeChatError:
            return None
        try:
            handle = user32.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return None
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return None
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()


# ---------------------------------------------------------------------------
# 系统状态
# ---------------------------------------------------------------------------
def is_screen_locked() -> bool:
    hdesk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not hdesk:
        return True
    try:
        return not user32.SwitchDesktop(hdesk)
    finally:
        user32.CloseDesktop(hdesk)


def user_idle_seconds() -> float:
    info = LASTINPUTINFO(cbSize=ctypes.sizeof(LASTINPUTINFO))
    if not user32.GetLastInputInfo(ctypes.byref(info)):
        return 1e9
    return ((kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF) / 1000.0


def keep_awake(enable: bool, display: bool = True) -> None:
    """阻止系统睡眠（以及关闭屏幕）。注意：不能阻止锁屏。"""
    flags = ES_CONTINUOUS
    if enable:
        flags |= ES_SYSTEM_REQUIRED | (ES_DISPLAY_REQUIRED if display else 0)
    kernel32.SetThreadExecutionState(flags)


def set_dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 窗口
# ---------------------------------------------------------------------------
def _process_name(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(h)


def _window_pid(hwnd) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _window_text(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _window_rect(hwnd):
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


class _Win:
    def __init__(self, hwnd, pid):
        self.hwnd, self.pid = hwnd, pid
        self.title = _window_text(hwnd)
        self.visible = bool(user32.IsWindowVisible(hwnd))
        self.iconic = bool(user32.IsIconic(hwnd))
        l, t, r, b = _window_rect(hwnd)
        self.width, self.height = r - l, b - t

    def __repr__(self):
        return f"<hwnd={self.hwnd} title={self.title!r} visible={self.visible} size={self.width}x{self.height}>"


def find_wechat_windows() -> List[_Win]:
    result: List[_Win] = []
    name_cache = {}

    def callback(hwnd, _):
        pid = _window_pid(hwnd)
        if pid not in name_cache:
            name_cache[pid] = _process_name(pid)
        if name_cache[pid] in WECHAT_PROCESSES:
            result.append(_Win(hwnd, pid))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    return result


def find_main_window() -> Optional[_Win]:
    """微信主窗口：标题为“微信/Weixin/WeChat”，且尺寸不是登录框那么小（最小化时单独放行）。"""
    candidates = [w for w in find_wechat_windows() if w.title.strip().lower() in WECHAT_TITLES]
    candidates = [w for w in candidates if w.iconic or (w.width >= 500 and w.height >= 400)]
    if not candidates:
        return None
    candidates.sort(key=lambda w: (w.visible and not w.iconic, w.width * w.height), reverse=True)
    return candidates[0]


def is_wechat_hwnd(hwnd) -> bool:
    return bool(hwnd) and _process_name(_window_pid(hwnd)) in WECHAT_PROCESSES


def foreground_is_wechat() -> bool:
    return is_wechat_hwnd(user32.GetForegroundWindow())


def _force_foreground(hwnd) -> None:
    fg = user32.GetForegroundWindow()
    cur_tid = kernel32.GetCurrentThreadId()
    fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
    attached = False
    if fg_tid and fg_tid != cur_tid:
        attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
    try:
        user32.BringWindowToTop(hwnd)
        if not user32.SetForegroundWindow(hwnd):
            press("alt", hold=0.01)  # 绕过前台锁
            user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_tid, False)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------
def _sleep(value) -> None:
    """value 可以是数字，也可以是 [min, max] 表示随机区间。"""
    if isinstance(value, (list, tuple)):
        time.sleep(random.uniform(float(value[0]), float(value[1])))
    else:
        time.sleep(float(value))


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _wait(fn, timeout: float, interval: float = 0.15):
    """轮询 fn() 直到返回真值或超时。"""
    end = time.time() + timeout
    while True:
        try:
            v = fn()
        except Exception:
            v = None
        if v or time.time() >= end:
            return v
        time.sleep(interval)


# ---------------------------------------------------------------------------
# 微信操作
# ---------------------------------------------------------------------------
class WeChat:
    def __init__(
        self,
        hotkey: str = "ctrl+alt+w",
        send_key: str = "enter",
        search_wait: float = 4.0,
        action_wait=(0.25, 0.45),
        screenshot_dir: Optional[str] = None,
    ):
        self.hotkey = hotkey
        self.send_key = send_key
        # 兼容旧配置中的 [min, max] 写法：取最大值作为搜索结果的最长等待时间
        self.search_timeout = max(search_wait) if isinstance(search_wait, (list, tuple)) else float(search_wait)
        self.search_timeout = max(self.search_timeout, 2.0)
        self.action_wait = action_wait
        self.screenshot_dir = screenshot_dir
        self._main: Optional[_Win] = None
        self._pil_warned = False
        self.last_sent_at: Optional[datetime] = None

    # -------- 窗口 --------
    def activate(self, attempts: int = 3) -> None:
        if not find_wechat_windows():
            raise WeChatError("未检测到微信进程，请先启动并登录微信")

        for i in range(attempts):
            win = find_main_window()
            if (win is None or not win.visible) and not foreground_is_wechat():
                log.debug("主窗口不可见，尝试快捷键 %s 唤出", self.hotkey)
                press_combo(self.hotkey)
                time.sleep(0.8)
                win = find_main_window()
            if win is None:
                raise WeChatError(
                    "找不到微信主窗口。请确认微信已登录，"
                    f"且“设置-快捷键-显示/隐藏窗口”为 {self.hotkey}"
                )
            if win.iconic:
                user32.ShowWindow(win.hwnd, SW_RESTORE)
                time.sleep(0.4)
            elif not win.visible:
                user32.ShowWindow(win.hwnd, SW_SHOW)
                time.sleep(0.4)
            _force_foreground(win.hwnd)
            time.sleep(0.3)
            if foreground_is_wechat():
                self._main = find_main_window() or win
                return
            log.debug("第 %d 次激活微信窗口失败", i + 1)
            time.sleep(0.5)
        raise WeChatError("无法将微信窗口切换到前台")

    def _root(self) -> auto.Control:
        if self._main is None:
            self.activate()
        root = auto.ControlFromHandle(self._main.hwnd)
        if root is None:
            raise WeChatError("无法读取微信界面")
        return root

    def _guard(self) -> None:
        """每次键盘输入前确认前台是微信，防止内容输入到其他程序。"""
        if not foreground_is_wechat():
            raise WeChatError("前台窗口不是微信（可能被其他窗口抢占焦点），已取消")

    # -------- 读取界面 --------
    def _chat_label(self) -> Optional[auto.Control]:
        """当前打开的聊天标题控件，没有打开聊天时返回 None。"""
        label = self._root().TextControl(
            searchDepth=30, Compare=lambda c, d: c.AutomationId.endswith("current_chat_name_label")
        )
        if not label.Exists(1.0, 0.1):
            return None
        return label

    def current_chat(self) -> Optional[str]:
        """当前打开的聊天名称（标题栏），没有打开聊天时返回 None。"""
        label = self._chat_label()
        return label.Name if label is not None else None

    def _title_matches(self, name: str, title_ctrl: Optional[auto.Control] = None) -> Tuple[bool, Optional[str]]:
        if title_ctrl is not None:
            try:
                title = title_ctrl.Name
                if title == name:
                    return True, title
            except Exception:
                pass
        title = self.current_chat()
        return title == name, title

    def _input_field(self) -> auto.Control:
        field = self._root().EditControl(searchDepth=30, AutomationId="chat_input_field")
        if not field.Exists(2.0, 0.1):
            raise WeChatError("找不到消息输入框")
        return field

    def _search_box(self) -> auto.Control:
        box = self._root().EditControl(
            searchDepth=20,
            Compare=lambda c, d: c.ClassName == "mmui::XValidatorTextEdit" and c.Name in SEARCH_BOX_NAMES,
        )
        if not box.Exists(3.0, 0.2):
            raise WeChatError("找不到微信搜索框（微信界面可能尚未加载完成，或版本不兼容）")
        return box

    def _search_item(self, name: str) -> Optional[auto.Control]:
        """在搜索结果中找名称完全一致的联系人/群聊。"""
        aids = {f"search_item_{name}", f"search_item_function_{name}"}
        roots = [self._root()]
        for w in find_wechat_windows():  # 搜索结果是一个独立的弹出窗口
            if w.visible and self._main and w.hwnd != self._main.hwnd and w.width > 100:
                c = auto.ControlFromHandle(w.hwnd)
                if c:
                    roots.append(c)
        for r in roots:
            lst = r.ListControl(searchDepth=6, AutomationId="search_list")
            if not lst.Exists(0, 0):
                continue
            for item in lst.GetChildren():
                if item.AutomationId in aids or (
                    item.ClassName == "mmui::SearchContentCellView" and item.Name == name
                ):
                    return item
        return None

    def last_message(self) -> Optional[str]:
        lst = self._root().ListControl(searchDepth=30, AutomationId="chat_message_list")
        if not lst.Exists(1.0, 0.1):
            return None
        children = lst.GetChildren()
        return children[-1].Name if children else None

    # -------- 操作 --------
    def open_chat(self, name: str) -> None:
        """打开与 name 的聊天窗口，并校验标题完全一致；失败则抛出异常。"""
        if self.current_chat() == name:
            log.debug("当前已是「%s」的聊天", name)
            return

        box = self._search_box()
        self._guard()
        box.Click(simulateMove=False)
        _sleep(self.action_wait)
        self._guard()
        press("ctrl", "a")
        Clipboard.set_text(name)
        press("ctrl", "v")

        item = _wait(lambda: self._search_item(name), self.search_timeout)
        if item is None:
            press("esc")
            raise WeChatError(f"搜索结果中没有名称完全为「{name}」的联系人或群聊，已取消（请检查名称/备注）")
        self._guard()
        item.Click(simulateMove=False)

        opened = _wait(lambda: self.current_chat() == name, 3.0)
        if not opened:
            title = self.current_chat()
            raise WeChatError(f"打开的聊天是「{title}」，与目标「{name}」不一致，已取消")

    def _prepare_input(self, name: str) -> auto.Control:
        """校验并聚焦输入框。"""
        field = self._input_field()
        if field.Name != name:
            raise WeChatError(f"输入框属于「{field.Name}」，与目标「{name}」不一致，已取消")
        self._guard()
        field.Click(simulateMove=False)
        _sleep(self.action_wait)
        focused = _wait(lambda: auto.GetFocusedControl().AutomationId == "chat_input_field", 1.5)
        if not focused:
            raise WeChatError("无法将焦点切到消息输入框，已取消")
        return field

    def _wait_for_send_at(
        self,
        name: str,
        send_at: Optional[datetime],
        guard: Optional[Callable[[], None]] = None,
        title_ctrl: Optional[auto.Control] = None,
    ) -> bool:
        if send_at is None:
            return False

        def step_guard() -> None:
            if guard is not None:
                guard()
            self._guard()

        step_guard()
        if datetime.now() >= send_at:
            return False
        log.info("前台发送已就绪，等待准点发送：%s（目标时间 %s）", name, send_at.strftime("%Y-%m-%d %H:%M:%S"))
        wait_until(send_at - timedelta(seconds=0.5), guard=step_guard)
        step_guard()
        ok, title = self._title_matches(name, title_ctrl)
        if not ok:
            press("ctrl", "a")
            press("delete")
            raise WeChatError(f"发送前校验失败：当前聊天是「{title}」，已清空输入框并取消")
        if auto.GetFocusedControl().AutomationId != "chat_input_field":
            raise WeChatError("发送前校验失败：焦点不在消息输入框，已取消")
        wait_until(send_at, guard=step_guard)
        return True

    def _clear_staged_input(self, name: str, title_ctrl: Optional[auto.Control] = None) -> None:
        try:
            if not foreground_is_wechat():
                return
            ok, _ = self._title_matches(name, title_ctrl)
            if ok and auto.GetFocusedControl().AutomationId == "chat_input_field":
                press("ctrl", "a")
                press("delete")
        except Exception:
            pass

    def _final_check_and_send(
        self,
        name: str,
        send_at: Optional[datetime] = None,
        guard: Optional[Callable[[], None]] = None,
        title_ctrl: Optional[auto.Control] = None,
    ) -> datetime:
        """按发送键前的最后校验，并在 send_at 到达时准点投递发送键。"""
        prechecked = self._wait_for_send_at(name, send_at, guard=guard, title_ctrl=title_ctrl)
        if guard is not None:
            guard()
        self._guard()
        if not prechecked:
            ok, title = self._title_matches(name, title_ctrl)
            if not ok:
                press("ctrl", "a")
                press("delete")
                raise WeChatError(f"发送前校验失败：当前聊天是「{title}」，已清空输入框并取消")
            if auto.GetFocusedControl().AutomationId != "chat_input_field":
                raise WeChatError("发送前校验失败：焦点不在消息输入框，已取消")
        sent_at = datetime.now()
        press_combo(self.send_key)
        self.last_sent_at = sent_at
        log.info("已按下发送键：%s（时间 %s）", name, fmt_ms(sent_at))
        _sleep(self.action_wait)
        return sent_at

    def _send_text(
        self,
        name: str,
        text: str,
        send_at: Optional[datetime] = None,
        guard: Optional[Callable[[], None]] = None,
        title_ctrl: Optional[auto.Control] = None,
    ) -> bool:
        self._prepare_input(name)
        press("ctrl", "a")  # 覆盖输入框中可能残留的草稿，避免草稿被一起发出
        Clipboard.set_text(text)
        time.sleep(0.1)
        press("ctrl", "v")
        _sleep(self.action_wait)
        try:
            self._final_check_and_send(name, send_at=send_at, guard=guard, title_ctrl=title_ctrl)
        except PreSendCancelled:
            self._clear_staged_input(name, title_ctrl)
            raise
        ok = _wait(lambda: _norm(self.last_message()) == _norm(text), 3.0)
        if not ok:
            log.warning("未能在消息列表中确认「%s」已发出，请查看截图核对", text[:30])
        return bool(ok)

    def _send_files(
        self,
        name: str,
        paths: Sequence[str],
        send_at: Optional[datetime] = None,
        guard: Optional[Callable[[], None]] = None,
        title_ctrl: Optional[auto.Control] = None,
    ) -> None:
        self._prepare_input(name)
        Clipboard.set_files(paths)
        time.sleep(0.1)
        press("ctrl", "v")
        time.sleep(0.8 + 0.2 * len(paths))
        try:
            self._final_check_and_send(name, send_at=send_at, guard=guard, title_ctrl=title_ctrl)
        except PreSendCancelled:
            self._clear_staged_input(name, title_ctrl)
            raise

    def screenshot(self, tag: str) -> Optional[str]:
        if not self.screenshot_dir or self._main is None:
            return None
        try:
            from PIL import ImageGrab
        except ImportError:
            if not self._pil_warned:
                log.warning("未安装 Pillow，跳过截图（pip install pillow）")
                self._pil_warned = True
            return None
        Path(self.screenshot_dir).mkdir(parents=True, exist_ok=True)
        safe = re.sub(r'[\\/:*?"<>|\s]+', "_", tag)[:40]
        path = os.path.join(self.screenshot_dir, f"{datetime.now():%Y%m%d_%H%M%S}_{safe}.png")
        try:
            ImageGrab.grab(bbox=_window_rect(self._main.hwnd), all_screens=True).save(path)
            return path
        except Exception as e:
            log.warning("截图失败：%s", e)
            return None

    # -------- 对外接口 --------
    def _precheck(self) -> None:
        if is_screen_locked():
            raise WeChatError("屏幕已锁定，无法操作微信（请关闭自动锁屏）")
        self.activate()

    def check(self, name: str) -> str:
        """只打开聊天并校验，不输入任何内容。返回当前聊天标题。"""
        self._precheck()
        self.open_chat(name)
        return self.current_chat() or ""

    def send(
        self,
        name: str,
        messages: Iterable[str] = (),
        files: Sequence[str] = (),
        send_at: Optional[datetime] = None,
        guard: Optional[Callable[[], None]] = None,
    ) -> bool:
        """给 name（联系人备注/群名，需完全一致）发送文本和文件。返回是否全部确认送达。"""
        messages = [m for m in messages if m and m.strip()]
        if not messages and not files:
            raise WeChatError("消息和文件都为空")
        self.last_sent_at = None
        self._precheck()
        self.open_chat(name)
        title_ctrl = self._chat_label()
        confirmed = True
        for idx, msg in enumerate(messages):
            confirmed &= self._send_text(
                name,
                msg,
                send_at=send_at if idx == 0 else None,
                guard=guard,
                title_ctrl=title_ctrl,
            )
        if files:
            self._send_files(
                name,
                files,
                send_at=send_at if not messages else None,
                guard=guard,
                title_ctrl=title_ctrl,
            )
        shot = self.screenshot(name)
        if shot:
            log.info("已保存发送截图：%s", shot)
        return confirmed


class ClipboardKeeper:
    """发送期间会占用剪贴板，结束后恢复原有的文本内容。"""

    def __enter__(self):
        self._text = Clipboard.get_text()
        return self

    def __exit__(self, *exc):
        if self._text is not None:
            try:
                Clipboard.set_text(self._text)
            except Exception:
                pass
        return False


class ForegroundKeeper:
    """发送结束后把焦点还给之前的窗口。"""

    def __enter__(self):
        self._hwnd = user32.GetForegroundWindow()
        return self

    def __exit__(self, *exc):
        if self._hwnd and not is_wechat_hwnd(self._hwnd):
            try:
                _force_foreground(self._hwnd)
            except Exception:
                pass
        return False
