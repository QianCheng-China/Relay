# -*- coding: utf-8 -*-
"""直连网络看门狗:设置开启时,GO 承载进程意外退出自动重启。

退避策略:连续失败时间隔翻倍(5→10→20→40→60 分钟封顶),成功后恢复 5 分钟。
避免 ps1 损坏/驱动不支持时每 5 分钟重试一次、无限刷日志。
"""
import threading
import time
from .. import db
from . import wfd
from ..logsetup import main as plog

_MIN_GAP = 300
_MAX_GAP = 3600


def _loop():
    gap = _MIN_GAP
    while True:
        time.sleep(gap)
        try:
            if db.get_setting("relay_wfd_on", "0") != "1":
                gap = _MIN_GAP
                continue
            if wfd.running():
                gap = _MIN_GAP
                continue
            ok, msg = wfd.start()
            if not ok:
                gap = min(_MAX_GAP, gap * 2)
                plog().warning("直连网络自动重启失败:%s,下次重试 %d 分钟后",
                               msg, gap // 60)
                continue
            time.sleep(30)            # 给承载进程 30 秒,确认它没有立刻退出
            if wfd.running():
                gap = _MIN_GAP
            else:
                gap = min(_MAX_GAP, gap * 2)
                plog().warning("直连网络承载进程启动后即退出(详见 wfd_go.log),"
                               "下次重试 %d 分钟后", gap // 60)
        except Exception:
            gap = min(_MAX_GAP, gap * 2)
            plog().exception("直连网络看门狗异常")


def start():
    threading.Thread(target=_loop, daemon=True).start()
