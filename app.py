"""核心逻辑：配置读写、执行任务、后台定时服务。命令行（main.py）和图形界面（gui.py）共用。"""
from __future__ import annotations

import copy
import json
import logging
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import uiautomation as auto
import yaml

import wechat
import locked_chat
from wake import WakePlan
from return_sleep import ReturnSleep
from scheduler import ConfigError, Task, render


def _get_base_dir() -> Path:
    compiled = globals().get("__compiled__")
    if compiled is not None:
        if getattr(compiled, "onefile_mode", False):
            containing_dir = getattr(compiled, "containing_dir", None)
            if containing_dir:
                return Path(containing_dir).resolve()
        return Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _get_base_dir()
DEFAULT_CONFIG = BASE_DIR / "tasks.yaml"
log = logging.getLogger("app")

# 同一时间只允许一个线程操作微信（定时任务与手动发送互斥）
WECHAT_LOCK = threading.Lock()

DEFAULT_SETTINGS: Dict[str, Any] = {
    "hotkey": "ctrl+alt+w",      # 微信“显示/隐藏窗口”快捷键（微信在托盘时用来唤出）
    "send_key": "enter",         # 微信发送键：enter 或 ctrl+enter
    "search_wait": 4,            # 等待搜索结果出现的最长时间（秒）
    "action_wait": [0.25, 0.45], # 每步操作间隔（秒）
    "target_interval": [2, 5],   # 发送给不同联系人之间的间隔（秒）
    "grace_seconds": 120,        # 计划时间已过去多少秒以内仍补发（含启动定时/保存任务时），超过则跳过
    "prepare_seconds": 20,       # 提前 N 秒完成切窗和填字，卡准计划时间发送；0 关闭
    "auto_stop": True,           # 没有待发送的任务时自动停止定时
    "retries": 1,                # 单个联系人发送失败后立即重试的次数
    "retry_minutes": 30,         # 定时发送失败后（如微信未登录），在多少分钟内继续延后重试；0 关闭
    "retry_interval": 3,         # 延后重试的间隔（分钟）
    "notify": True,              # 发送失败 / 重试成功 / 最终放弃时弹出系统通知
    "idle_wait": 10,             # 用户最近 N 秒内有键鼠操作时，等待空闲后再发送（0 关闭）
    "idle_max_wait": 120,        # 最多等待用户空闲多少秒
    "wake_enabled": True,
    "return_sleep": True,
    "keep_awake": False,          # 运行期间阻止电脑睡眠和熄屏
    "screenshot": True,          # 每次发送后截取微信窗口，保存在 logs/screenshots
    "restore_focus": True,       # 发送完成后切回原来的窗口
}


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def load_raw(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"settings": {}, "tasks": []}
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    data.setdefault("settings", {})
    data.setdefault("tasks", [])
    return data


def parse_config(data: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Task]]:
    settings = {**DEFAULT_SETTINGS, **(data.get("settings") or {})}
    tasks = [Task.parse(t, i) for i, t in enumerate(data.get("tasks") or [])]
    names = [t.name for t in tasks]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ConfigError(f"任务名称重复：{', '.join(dup)}")
    return settings, tasks


def load_config(path: Path) -> Tuple[Dict[str, Any], List[Task]]:
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    return parse_config(load_raw(path))


def save_raw(path: Path, data: Dict[str, Any]) -> None:
    parse_config(data)  # 先校验，避免写入无效配置
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# 微信定时消息配置（由图形界面保存；也可手动编辑，保存后自动生效）\n")
        yaml.safe_dump(data, f, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 执行记录：记住每个任务已处理到哪个计划时间，避免重启/重新加载配置后重复发送
# ---------------------------------------------------------------------------
STATE_FILE = BASE_DIR / "state.json"
_state_lock = threading.Lock()


def load_state() -> Dict[str, datetime]:
    with _state_lock:
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            return {k: datetime.fromisoformat(v) for k, v in raw.items()}
        except (OSError, ValueError, TypeError):
            return {}


def mark_done(task_name: str, slot: datetime) -> None:
    with _state_lock:
        try:
            raw = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        raw[task_name] = slot.isoformat(timespec="seconds")
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)


def plan_task(task: Task, settings: Dict[str, Any], state: Dict[str, datetime], now: Optional[datetime] = None) -> str:
    """
    计算任务的下一次执行时间（写入 task.slot / task.fire），返回状态：
        pending  有待执行的时间（可能是宽限时间内刚错过的，会立即补发）
        done     一次性任务已执行完
        expired  时间已过且超出宽限时间，不会发送
    """
    now = now or datetime.now()
    after = now - timedelta(seconds=float(settings.get("grace_seconds", 120)))
    done = state.get(task.name)
    if done and done >= after:
        after = done
    task.plan(after)
    if task.slot:
        return "pending"
    if done and task.schedule.at and max(task.schedule.at) <= done:
        return "done"
    return "expired"


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------
def make_client(settings: Dict[str, Any]) -> wechat.WeChat:
    return wechat.WeChat(
        hotkey=settings["hotkey"],
        send_key=settings["send_key"],
        search_wait=settings["search_wait"],
        action_wait=settings["action_wait"],
        screenshot_dir=str(BASE_DIR / "logs" / "screenshots") if settings["screenshot"] else None,
    )


def wait_user_idle(settings, stop: Optional[threading.Event] = None) -> None:
    need = float(settings["idle_wait"] or 0)
    if need <= 0:
        return
    deadline = time.time() + float(settings["idle_max_wait"])
    notified = False
    while wechat.user_idle_seconds() < need and time.time() < deadline:
        if stop is not None and stop.is_set():
            return
        if not notified:
            log.info("检测到您正在使用电脑，等待空闲 %ss 后再发送…", need)
            notified = True
        time.sleep(1)


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def run_task(
    task: Task,
    settings: Dict[str, Any],
    client: Optional[wechat.WeChat] = None,
    dry_run: bool = False,
    check_only: bool = False,
    wait_idle: bool = True,
    stop: Optional[threading.Event] = None,
    failures: Optional[List[Tuple[str, str]]] = None,
    send_at: Optional[datetime] = None,
    cancel: Optional[Callable[[], bool]] = None,
) -> bool:
    """
    执行一个任务。check_only=True 时只打开聊天并校验，不输入任何内容。返回是否全部成功。
    failures 不为 None 时，会把失败的 (联系人, 原因) 追加进去。
    send_at 不为 None 时，会在该时间之前先完成切窗/填字准备，再卡准 send_at 投递发送键。
    """
    failures = failures if failures is not None else []
    client = client or make_client(settings)
    now = datetime.now()
    render_at = send_at if (send_at and send_at > now) else now
    messages = [render(m, render_at) for m in task.messages]
    mode = "（仅校验）" if check_only else "（演练）" if dry_run else ""
    if send_at and send_at > now and not check_only and not dry_run:
        log.info("提前准备任务「%s」→ %s（目标发送时间 %s）", task.name, "、".join(task.targets),
                 send_at.strftime("%Y-%m-%d %H:%M:%S"))
    else:
        log.info("执行任务「%s」%s → %s", task.name, mode, "、".join(task.targets))
    if dry_run:
        for t in task.targets:
            log.info("  [演练] 发给 %s：%s %s", t, messages, task.files or "")
        return True

    if wait_idle and not check_only and not locked_chat.locked():
        wait_user_idle(settings, stop)

    def check_cancel() -> None:
        if (stop is not None and stop.is_set()) or (cancel is not None and cancel()):
            raise wechat.PreSendCancelled("准点发送前已取消")

    ok_all = True
    with WECHAT_LOCK:
        background = locked_chat.locked()
        with wechat.ForegroundKeeper() if settings["restore_focus"] and not background else _Null(), \
                wechat.ClipboardKeeper() if not background else _Null():
            for i, target in enumerate(task.targets):
                if stop is not None and stop.is_set():
                    if i == 0 and send_at is not None and datetime.now() < send_at:
                        raise wechat.PreSendCancelled("定时已停止")
                    log.info("已停止，剩余联系人未发送")
                    failures.extend((x, "定时已停止") for x in task.targets[i:])
                    return False
                if i:
                    wechat._sleep(settings["target_interval"])
                target_send_at = send_at if (i == 0 and send_at is not None) else None
                success, reason = False, ""
                for attempt in range(int(settings["retries"]) + 1):
                    try:
                        if target_send_at is not None:
                            check_cancel()
                        if stop is not None and stop.is_set():
                            raise wechat.WeChatError("定时已停止")
                        if background != locked_chat.locked():
                            raise wechat.WeChatError("Windows 会话状态变化，等待重试")
                        if background:
                            chat = locked_chat.LockedChat(client, target, stop)
                            if check_only:
                                chat.open()
                                log.info("锁屏校验通过：%s", target)
                            elif target_send_at is not None:
                                chat.send(messages, task.files, send_at=target_send_at, cancel=cancel)
                            else:
                                chat.send(messages, task.files)
                        elif check_only:
                            title = client.check(target)
                            log.info("  [校验通过] 已打开「%s」的聊天，未发送任何内容", title)
                        else:
                            if target_send_at is not None:
                                confirmed = client.send(
                                    target, messages, task.files, send_at=target_send_at, guard=check_cancel
                                )
                            else:
                                confirmed = client.send(target, messages, task.files)
                            sent_at = getattr(client, "last_sent_at", None)
                            ts = f"（发送时间 {wechat.fmt_ms(sent_at)}）" if isinstance(sent_at, datetime) else ""
                            log.info("  [成功] 已发送给 %s%s%s", target, ts, "" if confirmed else "（未能确认，请看截图）")
                        success = True
                        break
                    except wechat.PreSendCancelled:
                        log.info("  [已取消] %s：准点发送前服务停止或配置变更，未发送", target)
                        raise
                    except Exception as e:
                        reason = str(e) or type(e).__name__
                        log.error("  [失败] %s（第 %d 次）：%s", target, attempt + 1, e)
                        # 打开了错误聊天、找不到联系人等“校验失败”不立即重试
                        if is_permanent_error(reason) or reason == "定时已停止":
                            break
                        if isinstance(e, wechat.WeChatError) and ("不一致" in str(e) or "没有名称" in str(e)):
                            break
                        if attempt < int(settings["retries"]):
                            time.sleep(2)
                if not success:
                    failures.append((target, reason))
                ok_all &= success
    return ok_all


def is_permanent_error(reason: str) -> bool:
    """重试也无法解决的错误（配置问题），不进入延后重试。"""
    return any(k in reason for k in (locked_chat.UNCERTAIN, "没有名称", "文件不存在", "消息和文件都为空"))


def send_notify(settings: Dict[str, Any], title: str, body: str) -> None:
    if settings.get("notify", True):
        import notify
        notify.toast(title, body)


@dataclass
class RetryItem:
    task: Task                 # 只包含失败联系人的任务副本
    slot: datetime             # 原计划时间
    next_at: datetime          # 下次重试时间
    deadline: datetime         # 超过此时间放弃
    attempts: int = 0
    reasons: Dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 后台定时服务
# ---------------------------------------------------------------------------
class SchedulerService:
    def __init__(self, config_path: Path = DEFAULT_CONFIG, on_update: Optional[Callable[[], None]] = None):
        self.config_path = Path(config_path)
        self.on_update = on_update or (lambda: None)
        self.settings: Dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.tasks: List[Task] = []
        self.status: Dict[str, str] = {}
        self._dry_state: Dict[str, datetime] = {}
        self.retry_queue: List[RetryItem] = []
        self.dry_run = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._mtime = 0.0
        self._results = []

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, dry_run: bool = False) -> None:
        if self.running:
            return
        self.dry_run = dry_run
        self._reload(initial=True)
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="scheduler", daemon=False)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        if not self.running:
            self._thread = None
        self.on_update()

    def wait(self) -> None:
        while self.running:
            self._thread.join(0.5)

    # 演练模式下执行记录只保存在内存中，不影响真实的定时
    def _state(self) -> Dict[str, datetime]:
        return self._dry_state if self.dry_run else load_state()

    def _mark_done(self, t: Task) -> None:
        if self.dry_run:
            self._dry_state[t.name] = t.slot
        else:
            mark_done(t.name, t.slot)

    def _plan(self, t: Task, state: Dict[str, datetime]) -> str:
        status = plan_task(t, self.settings, state)
        self.status[t.name] = status
        return status

    def _reload(self, initial: bool = False) -> None:
        self.settings, self.tasks = load_config(self.config_path)
        self._mtime = self.config_path.stat().st_mtime
        if initial:
            self._dry_state = dict(load_state())
        state = self._state()
        self.status: Dict[str, str] = {}
        now = datetime.now()
        enabled = [t for t in self.tasks if t.enabled]
        for t in self.tasks:
            self._plan(t, state)
        log.info("%s %d 个任务（启用 %d 个）", "已加载" if initial else "配置已更新，重新加载", len(self.tasks), len(enabled))
        for t in enabled:
            st = self.status[t.name]
            if st == "pending":
                when = "已过计划时间，立即补发" if t.fire <= now else f"下次 {t.fire:%Y-%m-%d %H:%M:%S}"
                log.info("  · %s：%s，%s", t.name, t.schedule.describe(), when)
            elif st == "done":
                log.info("  · %s：%s，已发送过", t.name, t.schedule.describe())
            else:
                log.warning("  · %s：%s，时间已过去超过 %s 秒，不会发送（如需补发请修改时间）",
                            t.name, t.schedule.describe(), self.settings["grace_seconds"])

        # 任务被删除或停用后，取消其待重试的发送
        targets = {t.name: set(t.targets) for t in enabled}
        for r in list(self.retry_queue):
            allowed = targets.get(r.task.name, set())
            r.task.targets = [x for x in r.task.targets if x in allowed]
            if not r.task.targets:
                self.retry_queue.remove(r)
                log.info("任务「%s」已删除、停用或更换联系人，取消原重试", r.task.name)
        self.on_update()

    def pending(self) -> List[Task]:
        return [t for t in self.tasks if t.enabled and t.fire]

    def retry_info(self) -> Dict[str, RetryItem]:
        """任务名 -> 待重试项（供界面显示）。"""
        return {r.task.name: r for r in list(self.retry_queue)}

    def _next_due(self):
        times = [t.fire for t in self.pending()] + [r.next_at for r in self.retry_queue]
        return min(times, default=None)

    def _allow_sleep(self):
        return (not self._stop.is_set() and not WECHAT_LOCK.locked()
                and self.config_path.stat().st_mtime == self._mtime
                and self.settings["wake_enabled"] and self.settings["return_sleep"])

    def _run(self) -> None:
        with auto.UIAutomationInitializerInThread():
            alarm = WakePlan()
            standby = ReturnSleep()
            log.info("定时服务已启动%s", "（演练模式，不会真正发送）" if self.dry_run else "")
            try:
                while not self._stop.is_set():
                    self._results.clear()
                    if not self.dry_run:
                        try:
                            if self._allow_sleep():
                                standby.observe(alarm)
                            else:
                                standby.cancel("服务、设置或配置发生变化")
                        except Exception:
                            standby.cancel("无法核实唤醒或锁屏状态")
                            log.exception("检查自动回睡条件失败")
                        alarm.sync(self._next_due(), self.settings)
                    self._tick()
                    self._tick_retries()
                    waiting = False
                    if not self.dry_run and standby.woke:
                        try:
                            if self._allow_sleep():
                                result = all(self._results) if self._results else None
                                waiting = standby.after_tasks(result, self._next_due(), alarm, self._allow_sleep)
                            else:
                                standby.cancel("已停止或任务发生变化")
                        except Exception:
                            standby.cancel("无法安全回睡")
                            log.exception("恢复睡眠失败，保持运行")
                    if not waiting and self.settings.get("auto_stop", True) and not self.pending() and not self.retry_queue:
                        log.info("没有待发送的定时任务，自动停止定时")
                        break
                    self._stop.wait(1)
            finally:
                alarm.close()
                if self.retry_queue:
                    lost = "；".join(f"{r.task.name}→{'、'.join(r.task.targets)}" for r in self.retry_queue)
                    log.warning("定时已停止，以下待重试的发送已取消：%s", lost)
                    self.retry_queue.clear()
                log.info("定时服务已停止")
                self.on_update()

    # ---------- 失败处理 ----------
    def _on_failures(self, t: Task, slot: datetime, failures: List[Tuple[str, str]]) -> None:
        """定时发送有联系人失败：加入延后重试队列并提醒。"""
        failures = [(x, why) for x, why in failures if why != "定时已停止"]
        if not failures:
            return
        retryable = [(x, why) for x, why in failures if not is_permanent_error(why)]
        permanent = [(x, why) for x, why in failures if is_permanent_error(why)]
        window = float(self.settings.get("retry_minutes", 30) or 0)
        interval = max(float(self.settings.get("retry_interval", 3) or 3), 0.1)
        lines = [f"{x}：{why}" for x, why in failures]

        if retryable and window > 0:
            now = datetime.now()
            rt = copy.copy(t)
            rt.targets = [x for x, _ in retryable]
            rt.messages = [render(m, slot) for m in t.messages]  # 保持原计划时间的占位符内容
            item = RetryItem(task=rt, slot=slot, next_at=now + timedelta(minutes=interval),
                             deadline=now + timedelta(minutes=window), reasons=dict(retryable))
            self.retry_queue.append(item)
            log.warning("任务「%s」有 %d 个联系人发送失败，将在 %g 分钟内每 %g 分钟重试一次（下次 %s）",
                        t.name, len(retryable), window, interval, item.next_at.strftime("%H:%M:%S"))
            send_notify(self.settings, f"微信定时消息发送失败：{t.name}",
                        "\n".join(lines) + f"\n将在 {window:g} 分钟内自动重试，请检查微信是否已登录。")
        else:
            send_notify(self.settings, f"微信定时消息发送失败：{t.name}",
                        "\n".join(lines) + ("\n（请人工核对，不会自动重试）" if permanent else ""))

    def _tick_retries(self) -> None:
        now = datetime.now()
        for item in [r for r in self.retry_queue if r.next_at <= now]:
            if self._stop.is_set():
                return
            item.attempts += 1
            t = item.task
            log.info("重试任务「%s」（原计划 %s，第 %d 次重试）", t.name, item.slot.strftime("%H:%M"), item.attempts)
            failures: List[Tuple[str, str]] = []
            try:
                ok = run_task(t, self.settings, make_client(self.settings), stop=self._stop, failures=failures)
                self._results.append(ok and not failures)
            except Exception as e:
                self._results.append(False)
                log.exception("重试任务「%s」出错", t.name)
                failures = [(x, str(e)) for x in t.targets]
            failures = [(x, why) for x, why in failures if why != "定时已停止"]
            failed = {x for x, _ in failures}
            succeeded = [x for x in t.targets if x not in failed]
            if succeeded:
                log.info("  重试成功：%s", "、".join(succeeded))
                send_notify(self.settings, f"微信定时消息已补发：{t.name}",
                            f"重试成功：{'、'.join(succeeded)}（原计划 {item.slot:%H:%M}）")
            if not failures:
                self.retry_queue.remove(item)
            else:
                permanent = [(x, why) for x, why in failures if is_permanent_error(why)]
                if permanent:
                    send_notify(self.settings, f"请人工核对：{t.name}", "\n".join(f"{x}：{why}" for x, why in permanent))
                failures = [(x, why) for x, why in failures if not is_permanent_error(why)]
                if not failures:
                    self.retry_queue.remove(item)
                    self.on_update()
                    continue
                t.targets = [x for x, _ in failures]
                item.reasons = dict(failures)
                nxt = datetime.now() + timedelta(minutes=max(float(self.settings.get("retry_interval", 3) or 3), 0.1))
                if nxt > item.deadline or all(is_permanent_error(w) for _, w in failures):
                    self.retry_queue.remove(item)
                    lines = "\n".join(f"{x}：{why}" for x, why in failures)
                    log.error("任务「%s」重试 %d 次仍失败，已放弃：%s", t.name, item.attempts, lines.replace("\n", "；"))
                    send_notify(self.settings, f"微信定时消息最终发送失败：{t.name}",
                                f"已重试 {item.attempts} 次仍失败，消息未发出：\n{lines}")
                else:
                    item.next_at = nxt
                    log.warning("  仍有 %d 个联系人失败，下次重试 %s", len(failures), nxt.strftime("%H:%M:%S"))
            self.on_update()

    def _config_changed(self) -> bool:
        try:
            return self.config_path.stat().st_mtime != self._mtime
        except OSError:
            return False

    def _tick(self) -> None:
        try:
            if self.config_path.stat().st_mtime != self._mtime:
                time.sleep(0.3)
                self._reload()
        except (ConfigError, yaml.YAMLError, OSError) as e:
            self._mtime = self.config_path.stat().st_mtime if self.config_path.exists() else 0
            log.error("重新加载配置失败，继续使用旧配置：%s", e)

        now = datetime.now()
        lead = 0.0 if self.dry_run else max(0.0, min(90.0, float(self.settings.get("prepare_seconds", 0) or 0)))
        due = sorted(
            (t for t in self.pending() if t.fire - timedelta(seconds=lead) <= now),
            key=lambda x: x.fire,
        )
        for t in due:
            if self._stop.is_set() or self._config_changed():
                return
            late = (datetime.now() - t.fire).total_seconds()
            if late > float(self.settings["grace_seconds"]):
                log.warning("任务「%s」错过计划时间 %s（晚了 %ds），已跳过", t.name, t.slot, late)
            else:
                failures: List[Tuple[str, str]] = []
                send_at = t.fire if (lead > 0 and t.fire > datetime.now()) else None
                try:
                    ok = run_task(
                        t,
                        self.settings,
                        make_client(self.settings),
                        self.dry_run,
                        stop=self._stop,
                        failures=failures,
                        send_at=send_at,
                        cancel=self._config_changed if send_at is not None else None,
                    )
                    self._results.append(ok and not failures)
                except wechat.PreSendCancelled:
                    log.info("任务「%s」在准点发送前已取消，保留原计划等待后续处理", t.name)
                    return
                except Exception as e:
                    self._results.append(False)
                    log.exception("任务「%s」执行出错", t.name)
                    failures = [(x, str(e)) for x in t.targets]
                if failures and not self.dry_run:
                    self._on_failures(t, t.slot, failures)
            self._mark_done(t)
            if self._plan(t, self._state()) == "pending":
                log.info("任务「%s」下次执行：%s", t.name, t.fire.strftime("%Y-%m-%d %H:%M:%S"))
            elif any(r.task.name == t.name for r in self.retry_queue):
                log.info("任务「%s」没有后续计划，失败的联系人等待重试", t.name)
            else:
                log.info("任务「%s」本次处理结束，暂无后续计划", t.name)
            self.on_update()
