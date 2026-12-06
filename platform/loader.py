# -*- coding: utf-8 -*-
import importlib
import json
import os
import re
import traceback
from .config import APP_ROOT, APPS_JSON, app_data_dir
from .logsetup import main as plog
from .appapi import build

APPS = []  # App 元数据与加载状态


def ok_apps():
    return [m for m in APPS if m["status"] == "ok"]


def hold_prefixes():
    pfs = []
    for m in ok_apps():
        pfs.append("/" + m["key"])
        pfs.extend(m.get("hold_extras") or [])
    return tuple(pfs + ["/home"])


def _read_names():
    try:
        with open(APPS_JSON, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        plog().error("apps.json 读取失败:%s", e)
        return []
    if isinstance(raw, dict):
        raw = raw.get("apps") or []
    if not isinstance(raw, list):
        return []
    return [str(x).strip() for x in raw if str(x).strip()]


def _new_meta(name):
    return {"key": name, "status": None, "err": "", "trace": "", "bp": None, "mod": None,
            "data_dir": app_data_dir(name), "name": name, "version": "", "desc": "",
            "home": "/" + name, "hold_extras": [],
            "admin_path": "/admin/" + name, "admin_title": name + " 管理"}


def load_all(app):
    del APPS[:]
    names = _read_names()
    plog().info("apps.json:%s", "、".join(names) or "(空)")
    metas, mods = [], {}
    for name in names:
        meta = _new_meta(name)
        APPS.append(meta)
        if not re.match(r"^[A-Za-z0-9_]+$", name):
            meta["status"] = "fail"; meta["err"] = "存储名非法"; continue
        folder = os.path.join(APP_ROOT, name)
        if not os.path.isdir(folder):
            meta["status"] = "fail"; meta["err"] = "缺少目录 app/%s" % name; continue
        if not os.path.exists(os.path.join(folder, "main.py")):
            meta["status"] = "fail"; meta["err"] = "缺少 main.py"; continue
        dp = os.path.join(folder, "describe.json")
        if not os.path.exists(dp):
            meta["status"] = "fail"; meta["err"] = "缺少 describe.json"; continue
        try:
            with open(dp, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not d.get("name"):
                raise ValueError("缺少 name")
            meta["name"] = str(d["name"])
            meta["version"] = str(d.get("version") or "")
            meta["desc"] = str(d.get("description") or "")
            meta["home"] = str(d.get("home") or ("/" + name))
            hv = d.get("hold") or []
            if isinstance(hv, list):
                meta["hold_extras"] = [str(x).strip() for x in hv
                                       if str(x).strip().startswith("/")]
            ad = d.get("admin") or {}
            meta["admin_path"] = str(ad.get("path") or ("/admin/" + name))
            meta["admin_title"] = str(ad.get("title") or (meta["name"] + " 管理"))
        except Exception as e:
            meta["status"] = "fail"; meta["err"] = "describe.json 无效:%s" % e; continue
        try:
            meta["mod"] = importlib.import_module("app.%s.main" % name)
            mods[name] = meta["mod"]
            metas.append(meta)
        except Exception:
            meta["status"] = "fail"
            meta["err"] = "导入失败"
            meta["trace"] = traceback.format_exc()[-2000:]
            plog().error("App %s 导入失败", name, exc_info=True)
    ast = mods.get("assistant")
    for meta in metas:
        try:
            meta["mod"].init(build(meta), ast=ast)
        except Exception:
            meta["status"] = "fail"
            meta["err"] = "init 失败"
            meta["trace"] = traceback.format_exc()[-2000:]
            plog().error("App %s init 失败", meta["key"], exc_info=True)
            continue
        bp = getattr(meta["mod"], "bp", None)
        if bp is None:
            meta["status"] = "fail"; meta["err"] = "未提供 bp"; continue
        meta["bp"] = bp
        app.register_blueprint(bp)
        meta["status"] = "ok"
        plog().info("App %s(%s) 已挂载", meta["key"], meta["name"])


def start_backgrounds():
    for meta in ok_apps():
        fn = getattr(meta["mod"], "start_background", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                plog().error("App %s start_background 失败", meta["key"], exc_info=True)
