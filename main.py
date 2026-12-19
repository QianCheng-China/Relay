# -*- coding: utf-8 -*-
"""Relay 3.2 · CTU 60 主入口"""
import os
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

# pythonw 下 stdout/stderr 为 None,重定向到文件防崩溃
if sys.stdout is None or sys.stderr is None:
    _d = os.path.join(BASE, "platform_data", "log")
    os.makedirs(_d, exist_ok=True)
    if sys.stdout is None:
        sys.stdout = open(os.path.join(_d, "console.log"), "a", buffering=1,
                          encoding="utf-8", errors="ignore")
    if sys.stderr is None:
        sys.stderr = sys.stdout

_MUTEX_HANDLE = None  # 单实例互斥体句柄,持有到进程结束(内核对象随进程退出销毁)


def _single_instance_guard():
    """单实例保护:全机只允许一个 Relay 主进程,重复启动直接退出。

    背景:waitress/dnslib 均设置 SO_REUSEADDR,Windows 允许第二实例再绑同一
    端口(53/80),两实例同时监听并互相覆盖 DNS/防火墙状态——这是平板白屏的
    根因之一(net_diag 中 127.0.0.1:53 与 0.0.0.0:80 各出现两个 PID)。
    端口探测(bind 80)不可靠:结果取决于两边的 SO_REUSEADDR 组合,而
    waitress/dnslib 恰好都设了它。改用 Windows 命名互斥体:进程存活期间
    内核持有对象,第二个实例 CreateMutex 得到 ERROR_ALREADY_EXISTS(183)
    即判定重复。Global\\ 前缀覆盖所有登录会话。
    守卫自身出错时放行(fail-open),由 waitress 的端口报错兜底。"""
    global _MUTEX_HANDLE
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.CreateMutexW(None, 0, "Global\\RelayPlatformSingleton")
        if not h:
            return True
        if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            return False
        _MUTEX_HANDLE = h
        return True
    except Exception:
        return True


if __name__ == "__main__":
    if not _single_instance_guard():
        print("[Relay] 检测到已有实例在运行,本次启动退出", flush=True)
        raise SystemExit(0)
    from platform import bootstrap
    bootstrap()
