"""任务配置解析与下次运行时间计算。"""
from __future__ import annotations

import calendar
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Dict, List, Optional

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


class ConfigError(ValueError):
    pass


def _as_list(v) -> list:
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def parse_time(s) -> dtime:
    if isinstance(s, dtime):
        return s
    if isinstance(s, int) and not isinstance(s, bool) and 0 <= s < 24 * 60:
        # YAML 1.1 会把未加引号的 21:30 解析为 60 进制整数 1290
        return dtime(s // 60, s % 60)
    s = str(s).strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            pass
    raise ConfigError(f"时间格式应为 HH:MM 或 HH:MM:SS：{s!r}")


def parse_datetime(s) -> datetime:
    if isinstance(s, datetime):
        return s
    s = str(s).strip().replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    raise ConfigError(f"日期时间格式应为 YYYY-MM-DD HH:MM[:SS]：{s!r}")


@dataclass
class Schedule:
    type: str
    times: List[dtime] = field(default_factory=list)       # daily / weekly / monthly
    at: List[datetime] = field(default_factory=list)       # once
    days: List[int] = field(default_factory=list)          # weekly: 1-7；monthly: 1-31
    minutes: int = 0                                       # interval
    between: Optional[tuple] = None                        # interval 的生效时段

    @classmethod
    def parse(cls, d: Dict[str, Any]) -> "Schedule":
        if not isinstance(d, dict) or "type" not in d:
            raise ConfigError("schedule 必须包含 type 字段")
        t = str(d["type"]).lower()
        if t == "once":
            at = [parse_datetime(x) for x in _as_list(d.get("at"))]
            if not at:
                raise ConfigError("once 类型需要 at 字段")
            return cls(t, at=sorted(at))
        if t in ("daily", "weekly", "monthly"):
            times = sorted(parse_time(x) for x in _as_list(d.get("time")))
            if not times:
                raise ConfigError(f"{t} 类型需要 time 字段")
            days = [int(x) for x in _as_list(d.get("days"))]
            if t == "weekly" and (not days or any(not 1 <= x <= 7 for x in days)):
                raise ConfigError("weekly 类型需要 days 字段，取值 1-7（1=周一）")
            if t == "monthly" and (not days or any(not 1 <= x <= 31 for x in days)):
                raise ConfigError("monthly 类型需要 days 字段，取值 1-31")
            return cls(t, times=times, days=sorted(set(days)))
        if t == "interval":
            minutes = int(d.get("minutes", 0))
            if minutes <= 0:
                raise ConfigError("interval 类型需要正整数 minutes 字段")
            between = None
            if d.get("between"):
                b = _as_list(d["between"])
                if len(b) != 2:
                    raise ConfigError("between 格式应为 [\"09:00\", \"18:00\"]")
                between = (parse_time(b[0]), parse_time(b[1]))
            return cls(t, minutes=minutes, between=between)
        raise ConfigError(f"未知的 schedule.type：{t}（可选 once/daily/weekly/monthly/interval）")

    def next_after(self, after: datetime) -> Optional[datetime]:
        """返回严格晚于 after 的下一次触发时间；没有则返回 None。"""
        if self.type == "once":
            return next((t for t in self.at if t > after), None)

        if self.type == "interval":
            step = timedelta(minutes=self.minutes)
            day = after.date()
            for _ in range(400):  # 最多向后找 400 天
                base = datetime.combine(day, dtime())
                if after >= base:
                    k = int((after - base) / step) + 1
                    t = base + k * step
                else:
                    t = base
                while t.date() == day:
                    if self._in_between(t.time()):
                        return t
                    t += step
                day += timedelta(days=1)
            return None

        day = after.date()
        for _ in range(400):
            if self._day_matches(day):
                for tm in self.times:
                    t = datetime.combine(day, tm)
                    if t > after:
                        return t
            day += timedelta(days=1)
        return None

    def _day_matches(self, d: date) -> bool:
        if self.type == "daily":
            return True
        if self.type == "weekly":
            return d.isoweekday() in self.days
        if self.type == "monthly":
            last = calendar.monthrange(d.year, d.month)[1]
            return d.day in self.days and d.day <= last
        return False

    def _in_between(self, t: dtime) -> bool:
        if not self.between:
            return True
        start, end = self.between
        if start <= end:
            return start <= t <= end
        return t >= start or t <= end  # 跨午夜，例如 22:00 - 06:00

    def describe(self) -> str:
        fmt = lambda ts: ",".join(x.strftime("%H:%M:%S").removesuffix(":00") for x in ts)
        if self.type == "once":
            return "一次性 " + ", ".join(x.strftime("%Y-%m-%d %H:%M:%S").removesuffix(":00") for x in self.at)
        if self.type == "daily":
            return f"每天 {fmt(self.times)}"
        if self.type == "weekly":
            return "每" + "/".join(WEEKDAY_CN[d - 1] for d in self.days) + f" {fmt(self.times)}"
        if self.type == "monthly":
            return "每月 " + "/".join(f"{d}号" for d in self.days) + f" {fmt(self.times)}"
        s = f"每 {self.minutes} 分钟"
        if self.between:
            s += f"（{fmt(self.between[:1])}-{fmt(self.between[1:])}）"
        return s


@dataclass
class Task:
    name: str
    targets: List[str]
    messages: List[str]
    files: List[str]
    schedule: Schedule
    enabled: bool = True
    jitter: int = 0  # 随机延后 0~jitter 秒发送

    # 运行时状态
    slot: Optional[datetime] = None   # 计划时间
    fire: Optional[datetime] = None   # 计划时间 + 随机延迟

    @classmethod
    def parse(cls, d: Dict[str, Any], index: int) -> "Task":
        if not isinstance(d, dict):
            raise ConfigError(f"第 {index + 1} 个任务格式错误")
        name = str(d.get("name") or f"任务{index + 1}")
        try:
            targets = [str(x).strip() for x in _as_list(d.get("targets") or d.get("to")) if str(x).strip()]
            messages = [str(x) for x in _as_list(d.get("messages") or d.get("message"))]
            files = [str(x) for x in _as_list(d.get("files"))]
            if not targets:
                raise ConfigError("targets 不能为空")
            if not messages and not files:
                raise ConfigError("messages 和 files 至少填写一个")
            return cls(
                name=name,
                targets=targets,
                messages=messages,
                files=files,
                schedule=Schedule.parse(d.get("schedule")),
                enabled=bool(d.get("enabled", True)),
                jitter=max(0, int(d.get("jitter", 0))),
            )
        except ConfigError as e:
            raise ConfigError(f"任务「{name}」：{e}") from None

    def plan(self, after: datetime) -> None:
        self.slot = self.schedule.next_after(after)
        self.fire = self.slot + timedelta(seconds=random.randint(0, self.jitter)) if self.slot else None


def render(text: str, now: Optional[datetime] = None) -> str:
    """消息中的占位符：{date} {time} {datetime} {weekday}。"""
    now = now or datetime.now()
    return (
        text.replace("{datetime}", now.strftime("%Y-%m-%d %H:%M"))
        .replace("{date}", now.strftime("%Y-%m-%d"))
        .replace("{time}", now.strftime("%H:%M"))
        .replace("{weekday}", WEEKDAY_CN[now.weekday()])
    )
