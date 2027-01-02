# -*- coding: utf-8 -*-
"""本地推理进程管理(llama-server,OpenAI 兼容,仅绑 127.0.0.1)。
- ngl 留空 → 先试 GPU(99),失败自动降 CPU(0) 并记住结果(进程内)。
- 启动轮询 /health 最多 timeout 秒;失败原因(含日志尾部)存入状态供管理页显示。
- 看护线程每 30s 检查 enabled+auto_start 的本地服务,不健康则重启(5 分钟退避)。
- 进程输出写 DIR_LOG/localai_<id>.log;平台退出时 stop_all()。
对外:start/stop/status/start_all/stop_all。
"""
import atexit
import json
import os
import subprocess
import threading
import time

import requests

from . import ai
from .config import DIR_LOG, _NOWIN
from .logsetup import main as plog

_st = {}                              # sid → {state, proc, err, ngl, next}
_lock = threading.RLock()
_watch = [False]


def _cfg(s):
    try:
        return json.loads(s.get("local") or "{}")
    except Exception:
        return {}


def _port(s):
    try:
        return int(_cfg(s).get("port") or 8080)
    except (TypeError, ValueError):
        return 8080


def _healthy(port):
    try:
        return requests.get("http://127.0.0.1:%d/health" % port, timeout=2).status_code == 200
    except Exception:
        return False


def _log_tail(sid):
    try:
        with open(os.path.join(DIR_LOG, "localai_%d.log" % sid), "rb") as f:
            return f.read()[-160:].decode("utf-8", "ignore").strip()
    except OSError:
        return ""


def _spawn(sid, c, ngl):
    cmd = [c["bin"], "-m", c["model"], "--host", "127.0.0.1",
           "--port", str(int(c.get("port") or 8080)), "-c", str(int(c.get("ctx") or 4096)),
           "--parallel", str(int(c.get("np") or 2)), "-ngl", str(ngl)]
    cmd += (c.get("args") or "").split()
    lf = open(os.path.join(DIR_LOG, "localai_%d.log" % sid), "ab")
    return subprocess.Popen(cmd, stdout=lf, stderr=subprocess.STDOUT, creationflags=_NOWIN)


def _st_of(sid):
    return _st.setdefault(sid, {"state": "stopped", "proc": None, "err": "",
                                "ngl": None, "next": 0})


def start(sid, timeout=120):
    """启动本地服务。返回。"""
    s = ai.svc_get(sid)
    if not s or s.get("kind") != "local":
        return False, "非本地服务"
    c = _cfg(s)
    if not (c.get("bin") and os.path.exists(c["bin"])):
        return False, "llama-server 不存在"
    if not (c.get("model") and os.path.exists(c["model"])):
        return False, "模型文件不存在"
    with _lock:
        stop(sid, quiet=True)
        st = _st_of(sid)
        fixed = str(c.get("ngl") or "").strip()
        if fixed:
            seq = [fixed]
        elif st["ngl"] is not None:
            seq = [str(st["ngl"])]
        else:
            seq = ["99", "0"]
        st.update(state="starting", err="")
        port = int(c.get("port") or 8080)
        for ngl in seq:
            try:
                st["proc"] = _spawn(sid, c, ngl)
            except Exception as e:
                st["err"] = "启动失败: %s" % str(e)[:120]
                continue
            ok = False
            end = time.time() + timeout
            while time.time() < end:
                if st["proc"].poll() is not None:
                    break
                if _healthy(port):
                    ok = True
                    break
                time.sleep(1)
            if ok:
                st.update(state="running", ngl=ngl, err="")
                plog().info("本地 AI %s(%s) 已启动 port=%d ngl=%s", sid, s["name"], port, ngl)
                return True, "运行中"
            try:
                st["proc"].terminate()
            except Exception:
                pass
            st["proc"] = None
            tail = _log_tail(sid)
            st["err"] = ("GPU 启动失败" if ngl != "0" else "启动失败") + (": " + tail if tail else "")
        st["state"] = "error"
        return False, st["err"] or "启动失败"


def stop(sid, quiet=False):
    with _lock:
        st = _st.get(sid)
        if not st or not st.get("proc"):
            if st:
                st["state"] = "stopped"
            return True, "已停止"
        try:
            st["proc"].terminate()
            st["proc"].wait(5)
        except Exception:
            try:
                st["proc"].kill()
            except Exception:
                pass
        st.update(proc=None, state="stopped")
        if not quiet:
            plog().info("本地 AI %s 已停止", sid)
        return True, "已停止"


def status(sid):
    """刷新并返回 {state, err, ngl}。running 但进程退出/失联 → error。"""
    with _lock:
        st = _st_of(sid)
        if st["state"] == "running":
            s = ai.svc_get(sid)
            port = _port(s) if s else 0
            if not st.get("proc") or st["proc"].poll() is not None or not _healthy(port):
                st.update(state="error", err="进程无响应")
        return {"state": st["state"], "err": st["err"], "ngl": st["ngl"]}


def _loop():
    while True:
        time.sleep(30)
        try:
            for s in ai.svc_list():
                if s.get("kind") != "local" or not s["enabled"]:
                    continue
                if not _cfg(s).get("auto_start"):
                    continue
                st = _st_of(s["id"])
                if st["state"] in ("running", "starting"):
                    status(s["id"])
                    continue
                if time.time() < st.get("next", 0):
                    continue
                ok, _msg = start(s["id"], timeout=90)
                if not ok:
                    st["next"] = time.time() + 300
        except Exception:
            plog().exception("本地 AI 看护异常")


def start_all():
    """平台启动时调用:保证看护线程;按 auto_start 拉起本地服务。"""
    if not _watch[0]:
        _watch[0] = True
        threading.Thread(target=_loop, daemon=True).start()
        atexit.register(stop_all)
    for s in ai.svc_list():
        if s.get("kind") == "local" and s["enabled"] and _cfg(s).get("auto_start"):
            threading.Thread(target=start, args=(s["id"],), daemon=True).start()


def stop_all():
    with _lock:
        for sid in list(_st):
            stop(sid, quiet=True)
