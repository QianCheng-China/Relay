# -*- coding: utf-8 -*-
"""DIRECT 链路看门狗:DNS 链路漂移时自动自愈。

- relay_wfd_on=1 时,周期探测;probe()["ok"] 或 dns==hijack-ok → 正常,重置退避;
- 否则调用 wfd.heal() 自愈;按网卡设为 list/pass 的网络返回真实 IP 属健康,
  不再触发反复自愈;
- 连续失败时间隔翻倍(5→10→20→40→60 分钟封顶),成功后恢复 5 分钟。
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
            p = wfd.probe()
            if p.get("ok") or p["dns"] == "hijack-ok":
                gap = _MIN_GAP
                continue
            ok, msg = wfd.heal()
            p = wfd.probe()
            if (ok and (p.get("ok") or p["dns"] == "hijack-ok")):
                gap = _MIN_GAP
            else:
                gap = min(_MAX_GAP, gap * 2)
                plog().warning("DIRECT 链路自愈未完全恢复:%s,下次重试 %d 分钟后",
                               msg, gap // 60)
        except Exception:
            gap = min(_MAX_GAP, gap * 2)
            plog().exception("DIRECT 链路看门狗异常")


def start():
    threading.Thread(target=_loop, daemon=True).start()
