# -*- coding: utf-8 -*-
"""开机自启(HKCU Run 键,无需管理员权限)。管理页可开关。"""
import os
import subprocess
import sys
from .config import BASE_DIR, _NOWIN
from .logsetup import main as plog

_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
_NAME = "Relay"


def _command():
    exe = sys.executable or "pythonw.exe"
    d, _b = os.path.split(exe)
    pw = os.path.join(d, "pythonw.exe")
    if os.path.exists(pw):
        exe = pw
    return '"%s" "%s"' % (exe, os.path.join(BASE_DIR, "main.py"))


def enabled():
    try:
        out = subprocess.run(["reg", "query", _KEY, "/v", _NAME], capture_output=True,
                             timeout=5, creationflags=_NOWIN).stdout.decode("gbk", "ignore")
        return _NAME in out
    except Exception:
        return False


def enable():
    try:
        subprocess.run(["reg", "add", _KEY, "/v", _NAME, "/t", "REG_SZ",
                        "/d", _command(), "/f"], capture_output=True, timeout=5,
                       creationflags=_NOWIN)
        plog().info("开机自启:开启")
        return True, "已开启"
    except Exception as e:
        return False, str(e)[:80]


def disable():
    try:
        subprocess.run(["reg", "delete", _KEY, "/v", _NAME, "/f"], capture_output=True,
                       timeout=5, creationflags=_NOWIN)
        plog().info("开机自启:关闭")
        return True, "已关闭"
    except Exception as e:
        return False, str(e)[:80]
