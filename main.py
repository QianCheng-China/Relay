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

from platform import bootstrap

if __name__ == "__main__":
    bootstrap()
