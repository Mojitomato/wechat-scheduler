"""Locked-session text delivery without global keyboard or clipboard access."""
import ctypes as ct
import ctypes.wintypes as wt
from datetime import datetime, timedelta
import logging
import time

import wechat as w

log = logging.getLogger("app")
UNCERTAIN = "已尝试发送，请人工核对，禁止自动重发"

WM_ACTIVATE = 0x0006
WM_SETFOCUS = 0x0007
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001

w.user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
w.user32.PostMessageW.restype = wt.BOOL
w.user32.ScreenToClient.argtypes = [wt.HWND, ct.POINTER(wt.POINT)]
w.user32.ScreenToClient.restype = wt.BOOL
w.user32.GetClientRect.argtypes = [wt.HWND, ct.POINTER(wt.RECT)]
w.user32.GetClientRect.restype = wt.BOOL


def locked():
    # WTSINFOEXW (Windows 10/11). An inaccessible session is never treated as unlocked.
    api = ct.windll.wtsapi32
    ptr, size = ct.c_void_p(), ct.c_ulong()
    if not api.WTSQuerySessionInformationW(0, -1, 25, ct.byref(ptr), ct.byref(size)):
        raise w.WeChatError("无法查询 Windows 会话")
    try:
        if size.value < 20 or ct.c_ulong.from_address(ptr.value).value != 1:
            raise w.WeChatError("Windows 会话信息不完整")
        state = ct.c_int.from_address(ptr.value + 12).value
        flag = ct.c_int.from_address(ptr.value + 16).value
        if state != 0 or flag not in (0, 1):
            raise w.WeChatError("Windows 会话不可用")
        return flag == 0
    finally:
        api.WTSFreeMemory(ptr)


def require(condition, message):
    if not condition:
        raise w.WeChatError(message)


class LockedChat:
    def __init__(self, client, name, stop=None):
        self.client = client
        self.name = name
        self.stop = stop
        self.last_sent_at = None
        self.main = client._main = w.find_main_window()
        require(self.main, "未找到微信主窗口")
        self.root = client._root()

    def guard(self):
        require(not self.stop or not self.stop.is_set(), "定时已停止")
        require(locked(), "会话已解锁，取消后台操作")
        m = w.find_main_window()
        require(m and m.hwnd == self.main.hwnd and m.pid == self.main.pid, "微信窗口已变化")

    def matches(self):
        return self.client.current_chat() == self.name and self.client._input_field().Name == self.name

    def enter(self):
        sent_at = datetime.now()
        require(w.user32.PostMessageW(self.main.hwnd, WM_KEYDOWN, 13, 0x001C0001), "无法投递回车")
        w.user32.PostMessageW(self.main.hwnd, WM_KEYUP, 13, 0xC01C0001)
        self.last_sent_at = sent_at
        return sent_at

    def _focus(self, control, timeout=2):
        control.SetFocus()
        if not w._wait(lambda: control.HasKeyboardFocus, 0.5):
            self.guard()
            w.user32.PostMessageW(self.main.hwnd, WM_ACTIVATE, 1, 0)
            w.user32.PostMessageW(self.main.hwnd, WM_SETFOCUS, 0, 0)
            time.sleep(0.35)
            control.SetFocus()
        return bool(w._wait(lambda: control.HasKeyboardFocus, timeout))

    def _post_click(self, hwnd, item):
        if not hwnd:
            return False
        rect = getattr(item, "BoundingRectangle", None)
        if not rect or rect.right <= rect.left or rect.bottom <= rect.top:
            return False
        pt = wt.POINT((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        client = wt.RECT()
        if not w.user32.ScreenToClient(hwnd, ct.byref(pt)):
            return False
        if not w.user32.GetClientRect(hwnd, ct.byref(client)):
            return False
        if not (0 <= pt.x < client.right and 0 <= pt.y < client.bottom):
            return False
        lparam = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
        self.guard()
        w.user32.PostMessageW(hwnd, WM_MOUSEMOVE, 0, lparam)
        if not w.user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam):
            return False
        time.sleep(0.05)
        w.user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lparam)
        return True

    def _search_result(self):
        aids = {f"search_item_{self.name}", f"search_item_function_{self.name}"}
        for win in w.find_wechat_windows():
            if not (win.visible and not win.iconic and win.hwnd != self.main.hwnd and win.width > 100):
                continue
            ctrl = w.auto.ControlFromHandle(win.hwnd)
            if not ctrl:
                continue
            lst = ctrl.ListControl(searchDepth=6, AutomationId="search_list")
            if not lst.Exists(0, 0):
                continue
            for item in lst.GetChildren():
                if item.AutomationId in aids or (
                    item.ClassName == "mmui::SearchContentCellView" and item.Name == self.name
                ):
                    return item, win.hwnd
        item = self.client._search_item(self.name)
        if item:
            return item, None if self.main.iconic else self.main.hwnd
        return None

    def select(self, item, click_hwnd=None):
        self.guard()
        if click_hwnd and click_hwnd != self.main.hwnd and self._post_click(click_hwnd, item):
            if w._wait(self.matches, 2.0):
                return True
        for pattern, method in (("SelectionItem", "Select"), ("Invoke", "Invoke")):
            action = item.GetPattern(getattr(w.auto.PatternId, pattern + "Pattern"))
            if action:
                self.guard()
                getattr(action, method)()
                if w._wait(self.matches, 1.2):
                    return True
        if click_hwnd and click_hwnd == self.main.hwnd and self._post_click(click_hwnd, item):
            return bool(w._wait(self.matches, 2.0))
        return False

    def open(self):
        self.guard()
        sessions = self.root.ListControl(searchDepth=30, AutomationId="session_list")
        items = [c for c in sessions.GetChildren() if c.ClassName == "mmui::ChatSessionCell"
                 and c.AutomationId == "session_item_" + self.name] if sessions.Exists(0, 0) else []
        require(len(items) <= 1, "同名会话，已取消")
        if self.matches() or (items and self.select(items[0], None if self.main.iconic else self.main.hwnd)):
            return
        box = self.client._search_box()
        value = box.GetValuePattern()
        require(value and not value.Value, "搜索框已有内容，取消操作")
        self.guard()
        try:
            require(self._focus(box, 2), "无法聚焦微信搜索框")
            require(value.SetValue(self.name), "后台搜索失败")
            found = w._wait(self._search_result, self.client.search_timeout)
            require(found and value.Value == self.name, "锁屏未找到精确匹配的会话，请提前打开聊天")
            item, click_hwnd = found
            require(self.select(item, click_hwnd), "锁屏切换聊天失败，请提前打开聊天")
        finally:
            try:
                if locked() and value.Value == self.name:
                    value.SetValue("")
            except Exception:
                pass

    def history(self):
        rows = self.root.ListControl(searchDepth=30, AutomationId="chat_message_list").GetChildren()
        return {tuple(row.GetRuntimeId()): row.Name for row in rows}

    def send(self, messages, files, send_at=None, cancel=None):
        require(not files, "锁屏暂不支持文件，请解锁后发送")
        require(self.client.send_key.lower() == "enter", "锁屏发送需要微信和程序均设置 Enter")
        require(messages and all(s.strip() for s in messages), "消息和文件都为空")
        self.last_sent_at = None
        self.open()
        title_ctrl = self.client._chat_label() if isinstance(self.client, w.WeChat) else None

        def title_matches():
            if title_ctrl is not None:
                try:
                    return title_ctrl.Name == self.name
                except Exception:
                    pass
            return self.client.current_chat() == self.name

        def check_cancel():
            if (self.stop and self.stop.is_set()) or (cancel and cancel()):
                raise w.PreSendCancelled("准点发送前已取消")

        posted = False
        try:
            for idx, text in enumerate(messages):
                if idx == 0 and send_at is not None:
                    check_cancel()
                self.guard()
                field = self.client._input_field()
                require(title_matches() and field.Name == self.name, "聊天标题或输入框与目标不一致")
                value = field.GetValuePattern()

                def contents():
                    return value.Value, field.GetTextPattern().DocumentRange.GetText(-1)

                def fast_matches():
                    return title_matches() and field.Name == self.name

                require(contents() == ("", ""), "输入框有草稿，取消后台发送")
                require(self._focus(field, 2), "无法恢复微信输入焦点")
                before = self.history()
                self.guard()
                require(fast_matches() and contents() == ("", ""), "聊天或草稿已变化")
                try:
                    require(value.SetValue(text), "后台写入失败")
                    button = self.root.ButtonControl(searchDepth=32, Name="发送", ClassName="mmui::XOutlineButton")
                    require(w._wait(lambda: button.IsEnabled, 2), "发送按钮未启用")
                    require(fast_matches() and field.HasKeyboardFocus and contents() == (text, text),
                            "发送前核验失败，取消后台发送")
                    if idx == 0 and send_at is not None:
                        def wait_guard():
                            check_cancel()
                            self.guard()

                        wait_guard()
                        if datetime.now() < send_at:
                            log.info("锁屏发送已就绪，等待准点发送：%s（目标时间 %s）",
                                     self.name, send_at.strftime("%Y-%m-%d %H:%M:%S"))
                            w.wait_until(send_at - timedelta(seconds=0.5), guard=wait_guard)
                            wait_guard()
                            require(
                                fast_matches() and field.HasKeyboardFocus and contents() == (text, text)
                                and button.IsEnabled,
                                "准点发送前核验失败，取消后台发送",
                            )
                            w.wait_until(send_at, guard=wait_guard)
                        check_cancel()
                    self.guard()
                    posted = True
                    sent_at = self.enter()
                    log.info("锁屏已投递发送键：%s（时间 %s）", self.name, w.fmt_ms(sent_at))

                    def confirmed():
                        if not fast_matches() or contents() != ("", ""):
                            return False
                        return any(key not in before and body == text for key, body in self.history().items())

                    require(w._wait(confirmed, 8), "未确认新增聊天记录")
                    log.info("锁屏发送已核对新增记录：%s（发送时间 %s）", self.name, w.fmt_ms(sent_at))
                finally:
                    if locked() and fast_matches() and contents() == (text, text):
                        value.SetValue("")
        except Exception as exc:
            if posted:
                raise w.WeChatError(f"{UNCERTAIN}：{exc}") from exc
            raise
        return True
