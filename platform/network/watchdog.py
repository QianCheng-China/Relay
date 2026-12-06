# -*- coding: utf-8 -*-
"""直连网络看门狗:设置开启时,GO 承载进程意外退出自动重启。"""
import threading
import time
from .. import db
from . import wfd        # 修复:同上,从本包导入 wfd
from ..logsetup import main as plog


def _loop():
    while True:
        time.sleep(300)
        try:
            if db.get_setting("relay_wfd_on", "0") != "1":
                continue
            if not wfd.running():
                plog().warning("直连网络进程退出,自动重启")
                wfd.start()
        except Exception:
            plog().exception("直连网络看门狗异常")


def start():
    threading.Thread(target=_loop, daemon=True).start()
