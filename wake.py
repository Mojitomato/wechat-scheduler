"""Windows absolute wake timers. Owned by the scheduler thread."""
import ctypes as ct
import logging
import re
import subprocess
from datetime import datetime, timedelta

import wechat

log = logging.getLogger("app")
kernel = ct.WinDLL("kernel32", use_last_error=True)
kernel.CreateWaitableTimerW.restype = ct.c_void_p
kernel.SetWaitableTimer.argtypes = [ct.c_void_p, ct.POINTER(ct.c_longlong), ct.c_long,
                                    ct.c_void_p, ct.c_void_p, ct.c_int]


def power(*args):
    return subprocess.check_output(["powercfg.exe", *args], creationflags=subprocess.CREATE_NO_WINDOW,
                                   stderr=subprocess.STDOUT, timeout=8)


def active():
    return re.search(rb"[\da-fA-F-]{36}", power("/getactivescheme"))[0].decode()


def indices(scheme):
    raw = power("/query", scheme, "SUB_SLEEP", "RTCWAKE")
    ac, dc = re.findall(rb"0x[\da-fA-F]+", raw)[-2:]
    return {"ac": int(ac, 16), "dc": int(dc, 16)}


def set_index(scheme, source, value):
    power("/set" + source + "valueindex", scheme, "SUB_SLEEP", "RTCWAKE", str(value))


class WakePlan:
    def __init__(self):
        self.handle = None
        self.when = None
        self.armed_at = None
        self.original = {}
        self.failed_until = datetime.min
        self.check_at = datetime.min

    def enable(self, now):
        if now < self.check_at:
            return
        scheme = active()
        changed = False
        for src, old in indices(scheme).items():
            if old != 1:
                set_index(scheme, src, 1)
                self.original.setdefault((scheme, src), old)
                changed = True
                log.info("临时启用唤醒定时器 %s %s 原值 %s", scheme, src, old)
        if changed:
            if active() != scheme:
                raise RuntimeError("电源计划已切换")
            power("/setactive", scheme)
            if set(indices(scheme).values()) != {1}:
                raise RuntimeError("系统未启用唤醒定时器")
        self.check_at = now + timedelta(seconds=60)

    def arm(self, when):
        if self.when == when:
            return
        if not self.handle:
            self.handle = ct.c_void_p(kernel.CreateWaitableTimerW(None, True, None))
            if not self.handle:
                raise ct.WinError(ct.get_last_error())
        ticks = ct.c_longlong(int((when.timestamp() + 11644473600) * 10000000))
        ct.set_last_error(0)
        ok = kernel.SetWaitableTimer(self.handle, ct.byref(ticks), 0, None, None, True)
        if not ok or ct.get_last_error() == 50:
            raise ct.WinError(ct.get_last_error())
        self.when = when
        self.armed_at = datetime.now()
        log.info("已设置自动唤醒 %s", when.strftime("%Y-%m-%d %H:%M:%S"))

    def sync(self, due, settings):
        now = datetime.now()
        if not due or not settings["wake_enabled"]:
            self.close()
            if not settings["wake_enabled"] and settings["keep_awake"]:
                wechat.keep_awake(True)
            return
        near = due - timedelta(seconds=120)
        # During warm-up, retain a second alarm for a manual sleep.
        alarm = near if now < near else due - timedelta(seconds=12)
        if now < self.failed_until:
            wechat.keep_awake(True, False)
            return
        try:
            self.enable(now)
            if alarm > now:
                self.arm(alarm)
            elif due > now:
                self.arm(due)
            wechat.keep_awake(now >= near, False)
        except Exception as exc:
            self.failed_until = now + timedelta(seconds=30)
            log.error("自动唤醒设置失败，暂阻止自动睡眠，手动睡眠可能漏发：%s", exc)
            wechat.keep_awake(True, False)

    def close(self):
        if self.handle:
            kernel.CancelWaitableTimer(self.handle)
            kernel.CloseHandle(self.handle)
        self.handle = self.when = None
        self.check_at = self.failed_until = datetime.min
        for (scheme, src), value in list(self.original.items()):
            try:
                if indices(scheme)[src] == 1:
                    set_index(scheme, src, value)
                    if active() == scheme:
                        power("/setactive", scheme)
                    log.info("已恢复唤醒定时器 %s %s 至 %s", scheme, src, value)
                del self.original[scheme, src]
            except Exception:
                log.exception("恢复唤醒定时器失败 %s %s 原值 %s", scheme, src, value)
        wechat.keep_awake(False)
