# -*- coding: utf-8 -*-
import logging
import os
from .config import DIR_LOG

_main = None


def mklog(name, path=None):
    lg = logging.getLogger(name)
    lg.setLevel(logging.INFO)
    if path is None:
        path = os.path.join(DIR_LOG, name.replace(".", "_") + ".log")
    if not lg.handlers:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        h = logging.FileHandler(path, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        lg.addHandler(h)
        lg.propagate = False
    return lg


def main():
    global _main
    if _main is None:
        _main = mklog("relay.main", os.path.join(DIR_LOG, "relay.log"))
    return _main
