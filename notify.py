"""
Windows 系统通知（右下角 Toast）。

通过 PowerShell 调用系统自带的 Windows.UI.Notifications，无需安装额外依赖。
Toast 不会抢占焦点，因此不会干扰正在进行的微信自动操作（弹窗式提醒会）。
"""
from __future__ import annotations

import base64
import logging
import os
import subprocess

log = logging.getLogger("notify")

# 借用 PowerShell 的应用标识显示通知（未注册 AppID 的程序无法直接弹 Toast）
_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"

_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$t = [System.Security.SecurityElement]::Escape($env:WXS_TITLE)
$b = [System.Security.SecurityElement]::Escape($env:WXS_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast duration='long'><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual><audio src='ms-winsoundevent:Notification.Reminder'/></toast>")
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($env:WXS_APPID).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""
_ENCODED = base64.b64encode(_SCRIPT.encode("utf-16-le")).decode("ascii")
CREATE_NO_WINDOW = 0x08000000


def toast(title: str, body: str, wait: bool = False) -> bool:
    """弹出系统通知。默认不等待（后台进程），wait=True 时等待并返回是否成功。"""
    env = dict(os.environ, WXS_TITLE=title[:120], WXS_BODY=body[:400], WXS_APPID=_APP_ID)
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-EncodedCommand", _ENCODED]
    try:
        p = subprocess.Popen(cmd, env=env, creationflags=CREATE_NO_WINDOW,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if wait:
            _, err = p.communicate(timeout=20)
            if p.returncode != 0:
                log.warning("系统通知发送失败：%s", err.decode("gbk", "replace").strip()[:200])
                return False
        return True
    except Exception as e:
        log.warning("系统通知发送失败：%s", e)
        return False
