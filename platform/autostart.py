# -*- coding: utf-8 -*-
"""开机自启:优先"最高权限计划任务"(schtasks /SC ONLOGON /RL HIGHEST),
失败(当前进程非管理员)则回退 HKCU Run(普通权限)。管理页可开关并显示模式。

为什么必须最高权限:非管理员运行时 机制B(Set-DnsClientServerAddress)、
防火墙规则、weakhost、NetTrace 抓包全部失败,等于只剩 DNS 监听本身。
做法:先试建计划任务;成功则删除 HKCU 旧项避免双启动;失败再写 HKCU。
教官认证机通常自动登录,ONLOGON 触发即可;单实例互斥体兜底重复启动。
"""
import os
import subprocess
import sys
from .config import BASE_DIR, _NOWIN
from .logsetup import main as plog

_TASK = "Relay"
_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run"
_NAME = "Relay"


def _command():
    exe = sys.executable or "pythonw.exe"
    d, _b = os.path.split(exe)
    pw = os.path.join(d, "pythonw.exe")
    if os.path.exists(pw):
        exe = pw
    return '"%s" "%s"' % (exe, os.path.join(BASE_DIR, "main.py"))


def _run(cmd, timeout=10):
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=_NOWIN)


def _tail(r):
    try:
        return (r.stderr or r.stdout or b"").decode("gbk", "ignore").strip()[-120:]
    except Exception:
        return ""


def task_enabled():
    try:
        return _run(["schtasks", "/Query", "/TN", _TASK], timeout=8).returncode == 0
    except Exception:
        return False


def run_enabled():
    try:
        out = _run(["reg", "query", _KEY, "/v", _NAME], timeout=5).stdout
        return _NAME in out.decode("gbk", "ignore")
    except Exception:
        return False


def enabled():
    return task_enabled() or run_enabled()


def mode():
    """管理页显示用。"""
    if task_enabled():
        return "计划任务(最高权限)"
    if run_enabled():
        return ("HKCU Run(普通权限:DNS 接管/防火墙/weakhost 会失败;"
                "请以管理员运行 Relay 后在此关闭再开启)")
    return "关闭"


def enable():
    cmd = _command()
    try:
        r = _run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", _TASK,
                  "/TR", cmd, "/RL", "HIGHEST"], timeout=15)
        if r.returncode == 0:
            _run(["reg", "delete", _KEY, "/v", _NAME, "/f"], timeout=5)
            plog().info("开机自启:计划任务(最高权限)已创建")
            return True, "已开启(计划任务·最高权限)"
        plog().warning("开机自启:计划任务创建失败(%s),回退 HKCU Run(普通权限)",
                       _tail(r))
    except Exception as e:
        plog().warning("开机自启:计划任务异常:%s", str(e)[:80])
    try:
        r2 = _run(["reg", "add", _KEY, "/v", _NAME, "/t", "REG_SZ", "/d", cmd,
                   "/f"], timeout=5)
        if r2.returncode == 0:
            plog().info("开机自启:HKCU Run(普通权限)已开启")
            return True, "已开启(HKCU Run·普通权限,DNS 接管会失败;请以管理员运行后重新开启)"
        return False, _tail(r2)
    except Exception as e:
        return False, str(e)[:80]


def disable():
    try:
        _run(["schtasks", "/Delete", "/TN", _TASK, "/F"], timeout=10)
        _run(["reg", "delete", _KEY, "/v", _NAME, "/f"], timeout=5)
        plog().info("开机自启:关闭")
        return True, "已关闭"
    except Exception as e:
        return False, str(e)[:80]
