"""
微信定时消息 —— 命令行入口（图形界面请运行 gui.py）

    python main.py                       启动定时任务（读取 tasks.yaml）
    python main.py run --dry-run         演练：只打印，不发送
    python main.py list                  查看任务及下次发送时间
    python main.py check -t 朝曦          只打开聊天并校验，不发送任何内容
    python main.py send -t 朝曦 -m "测试"  立即发送
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yaml

import app
import wechat
from scheduler import ConfigError, Task


def setup_logging(verbose: bool = False) -> None:
    log_dir = app.BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = RotatingFileHandler(log_dir / "wechat-scheduler.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    for noisy in ("PIL", "comtypes"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _settings(config: Path):
    return app.load_config(config)[0] if config.exists() else dict(app.DEFAULT_SETTINGS)


def cmd_list(args) -> int:
    settings, tasks = app.load_config(Path(args.config))
    state = app.load_state()
    now = datetime.now()
    if not tasks:
        print("没有配置任何任务")
    for t in tasks:
        status = app.plan_task(t, settings, state, now)
        if status == "done":
            nxt = "已完成"
        elif status == "expired":
            nxt = "已过期（不会发送）"
        else:
            nxt = "立即补发" if t.slot <= now else t.slot.strftime("%Y-%m-%d %H:%M:%S")
        flag = "" if t.enabled else "（已停用）"
        print(f"- {t.name}{flag}\n    对象：{'、'.join(t.targets)}\n    计划：{t.schedule.describe()}\n    下次：{nxt}")
    return 0


def _adhoc_task(args) -> Task:
    return Task.parse(
        {"name": "手动", "targets": args.to, "messages": getattr(args, "msg", None) or ["(check)"],
         "files": getattr(args, "file", None) or [], "schedule": {"type": "daily", "time": "00:00"}},
        0,
    )


def cmd_send(args) -> int:
    settings = _settings(Path(args.config))
    ok = app.run_task(_adhoc_task(args), settings, dry_run=args.dry_run, wait_idle=False)
    return 0 if ok else 1


def cmd_check(args) -> int:
    settings = _settings(Path(args.config))
    ok = app.run_task(_adhoc_task(args), settings, check_only=True, wait_idle=False)
    return 0 if ok else 1


def cmd_run(args) -> int:
    svc = app.SchedulerService(Path(args.config))
    svc.start(dry_run=args.dry_run)
    print("按 Ctrl+C 退出")
    try:
        svc.wait()
    except KeyboardInterrupt:
        svc.stop()
    return 0


def main(argv=None) -> int:
    wechat.set_dpi_aware()
    p = argparse.ArgumentParser(description="微信定时消息（无需讲述人模式）")
    p.add_argument("-c", "--config", default=str(app.DEFAULT_CONFIG), help="配置文件路径")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    sub = p.add_subparsers(dest="cmd")

    pr = sub.add_parser("run", help="启动定时任务（默认）")
    pr.add_argument("--dry-run", action="store_true", help="演练，只打印不发送")

    sub.add_parser("list", help="查看任务及下次发送时间")

    pc = sub.add_parser("check", help="只打开聊天并校验，不发送")
    pc.add_argument("-t", "--to", action="append", required=True, help="联系人备注/群名（需完全一致）")

    ps = sub.add_parser("send", help="立即发送")
    ps.add_argument("-t", "--to", action="append", required=True, help="联系人备注/群名（需完全一致）")
    ps.add_argument("-m", "--msg", action="append", help="消息内容，可多次指定")
    ps.add_argument("-f", "--file", action="append", help="文件路径，可多次指定")
    ps.add_argument("--dry-run", action="store_true")

    args = p.parse_args(argv)
    setup_logging(args.verbose)
    if args.cmd is None:
        args.cmd, args.dry_run = "run", False
    try:
        return {"run": cmd_run, "list": cmd_list, "send": cmd_send, "check": cmd_check}[args.cmd](args)
    except (ConfigError, yaml.YAMLError) as e:
        logging.getLogger("main").error("配置错误：%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
