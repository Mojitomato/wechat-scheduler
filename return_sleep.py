"""Return to standby only after a verified unattended scheduler wake."""
import ctypes as ct
import logging
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import locked_chat
import wechat

log = logging.getLogger("app")
kernel = ct.WinDLL("kernel32", use_last_error=True)
kernel.GetTickCount64.restype = ct.c_ulonglong
DELAY = 30
NEAR = timedelta(minutes=5)


def sleep_clock():
    awake = ct.c_ulonglong()
    if not kernel.QueryUnbiasedInterruptTime(ct.byref(awake)):
        raise ct.WinError(ct.get_last_error())
    return kernel.GetTickCount64() / 1000 - awake.value / 10_000_000


def last_wake():
    query = "*[System[Provider[@Name='Microsoft-Windows-Power-Troubleshooter'] and EventID=1]]"
    path = os.path.join(os.environ["SystemRoot"], "System32", "wevtutil.exe")
    # Request UTF-16 with BOM. Default redirected output uses the local code page.
    xml = subprocess.check_output([path, "qe", "System", "/q:" + query, "/rd:true", "/c:1", "/f:xml", "/uni:true"],
                                  timeout=3, creationflags=subprocess.CREATE_NO_WINDOW)
    data = {e.get("Name"): e.text for e in ET.fromstring(xml).findall(".//{*}Data")}
    def local(key):
        return datetime.fromisoformat(data[key][:26] + "+00:00").astimezone().replace(tzinfo=None)
    return local("SleepTime"), local("WakeTime"), data.get("WakeTimerOwner") or ""


def owner_path():
    drive, path = os.path.splitdrive(sys._base_executable)
    device = ct.create_unicode_buffer(1024)
    if not kernel.QueryDosDeviceW(drive, device, len(device)):
        raise ct.WinError(ct.get_last_error())
    return device.value + path


def still_locked(woke):
    # WeChat automation can coincide with input activity on the locked desktop.
    # Keep the session and clock checks independent of GetLastInputInfo.
    if not locked_chat.locked():
        log.info("回睡检查未通过：Windows 已解锁")
        return False
    if datetime.now() < woke:
        log.warning("回睡检查未通过：系统时间早于唤醒时间")
        return False
    return True


def suspend(allowed):
    # Limit SeShutdownPrivilege to this operation and restore its previous state.
    adv = ct.WinDLL("advapi32", use_last_error=True)
    power = ct.WinDLL("powrprof", use_last_error=True)
    power.SetSuspendState.restype = ct.c_ubyte
    token = ct.c_void_p()
    if not adv.OpenProcessToken(ct.c_void_p(-1), 0x28, ct.byref(token)):
        raise ct.WinError(ct.get_last_error())
    try:
        request = (ct.c_ulong * 4)(1, 0, 0, 2)
        previous = (ct.c_ulong * 4)()
        length = ct.c_ulong()
        if not adv.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ct.byref(request, 4)):
            raise ct.WinError(ct.get_last_error())
        ct.set_last_error(0)
        if not adv.AdjustTokenPrivileges(token, False, request, ct.sizeof(previous),
                                         previous, ct.byref(length)) or ct.get_last_error():
            raise ct.WinError(ct.get_last_error())
        try:
            if allowed():
                log.info("已确认仍处于锁屏状态，正在恢复睡眠")
                if not power.SetSuspendState(False, False, False):
                    raise ct.WinError(ct.get_last_error())
            else:
                log.info("睡眠前检查未通过，取消恢复睡眠")
        finally:
            if previous[0]:
                adv.AdjustTokenPrivileges(token, False, previous, 0, None, None)
    finally:
        kernel.CloseHandle(token)


class ReturnSleep:
    def __init__(self):
        self.clock = None
        self.seen_at = None
        self.before_sleep = None
        self.resumed_at = None
        self.candidate = None
        self.woke = None
        self.deadline = None

    def cancel(self, reason):
        if self.woke or self.candidate:
            log.info("取消自动回睡：%s", reason)
        self.candidate = self.woke = self.deadline = None
        self.before_sleep = self.resumed_at = None

    def observe(self, alarm):
        # Read the old manual-reset timer before WakePlan replaces it.
        now = datetime.now()
        prev_seen = self.seen_at
        self.seen_at = now
        current = sleep_clock()
        resumed = self.clock is not None and current - self.clock > 1
        self.clock = current
        if resumed:
            self.cancel("检测到新的睡眠周期")
            if alarm.when and alarm.handle:
                self.before_sleep = prev_seen
                self.resumed_at = now
                self.candidate = (alarm.when, alarm.armed_at, time.monotonic() + 6)
            else:
                log.info("跳过回睡：唤醒前没有本程序的定时器")
        if self.candidate:
            if not locked_chat.locked():
                self.cancel("核对唤醒来源期间已解锁")
                return
            when, armed, until = self.candidate
            if time.monotonic() > until:
                self.cancel("无法确认本次唤醒来源")
                return
            if alarm.when != when or kernel.WaitForSingleObject(alarm.handle, 0) == 0:
                try:
                    slept, woke, owner = last_wake()
                except (ET.ParseError, KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
                    log.warning("暂时无法读取唤醒记录，将在核对期限内重试：%s", exc)
                    return
                if (slept < armed
                        or (self.before_sleep is not None and woke < self.before_sleep - timedelta(seconds=1))
                        or (self.resumed_at is not None and woke < self.resumed_at - timedelta(seconds=30))):
                    log.info("读到上一次唤醒记录（%s），等待本次系统事件", woke)
                    return
                if abs((woke - when).total_seconds()) > 90:
                    self.cancel(f"实际唤醒 {woke:%H:%M:%S} 与计划 {when:%H:%M:%S} 相差超过 90 秒")
                    return
                if owner.casefold() != owner_path().casefold():
                    self.cancel(f"唤醒来源不匹配：{os.path.basename(owner) or '未知'}")
                    return
                self.candidate = None
                self.before_sleep = self.resumed_at = None
                self.woke = woke
                log.info("已核对本程序定时唤醒 %s，锁屏期间忽略键鼠活动，解锁取消回睡",
                         woke.isoformat(timespec="milliseconds"))
        if self.woke and not still_locked(self.woke):
            self.cancel("锁屏或时间检查未通过")

    def after_tasks(self, result, due, alarm, allowed):
        if not self.woke:
            return False
        if not still_locked(self.woke):
            self.cancel("锁屏或时间检查未通过")
            return False
        if result is False:
            self.deadline = None
            if not due or due > datetime.now() + NEAR:
                self.cancel("本次发送未全部确认")
                return False
        if due and due <= datetime.now() + NEAR:
            if result is not None:
                log.info("5 分钟内还有任务或重试，暂不回睡")
            self.deadline = None
            wechat.keep_awake(True, False)
            return False
        if result is True:
            self.deadline = time.monotonic() + DELAY
            log.info("发送完成，%d 秒后恢复睡眠，解锁可取消", DELAY)
        if self.deadline is None:
            self.cancel("无已完成的发送任务")
            return False
        if time.monotonic() < self.deadline:
            return True
        woke = self.woke
        self.woke = self.deadline = None
        if due and (alarm.when != due - timedelta(seconds=120) or alarm.failed_until > datetime.now()):
            log.warning("下一次唤醒尚未就绪，取消恢复睡眠")
            return False
        if not due:
            alarm.close()
        else:
            wechat.keep_awake(False)
        suspend(lambda: allowed() and abs(sleep_clock() - self.clock) < 1 and still_locked(woke))
        return False
