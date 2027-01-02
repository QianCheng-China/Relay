# -*- coding: utf-8 -*-
"""平台 AI 网关:服务(在线/本地)与任务分配。
- 服务存 common.db ai_services;任务由各 App 在 init 时经 api.ai_register_task 注册,存 ai_tasks。
  本模块不硬编码任何任务;任务必须显式指定服务,无默认回退。
- 统一 OpenAI 兼容协议;联网搜索按服务 web 模式注入:zhipu/dashscope/openai/kimi。
- 兼容:ai_post 不带 task/svc → 读旧 settings(ai_base/ai_model/ai_api_key),仅供未迁移调用方。
对外:ensure_tables/register_task/task_list/svc_*/task_*/ai_post/ai_embed/ai_svc_options/svc_test。
"""
import threading
import time

import requests

from . import db

_COLS = ("id", "name", "kind", "stype", "base", "model", "api_key",
         "ctx_window", "web", "enabled", "local")
_reg = {}                                # key → (label, stype),进程内
_lock = threading.RLock()


def ensure_tables():
    db.dbq(db.COMMON_DB, """CREATE TABLE IF NOT EXISTS ai_services(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT DEFAULT 'online',
      stype TEXT DEFAULT 'chat', base TEXT DEFAULT '', model TEXT DEFAULT '',
      api_key TEXT DEFAULT '', ctx_window INTEGER DEFAULT 0, web TEXT DEFAULT '',
      enabled INTEGER DEFAULT 1, local TEXT DEFAULT '')""")
    db.dbq(db.COMMON_DB, "CREATE TABLE IF NOT EXISTS ai_tasks(k TEXT PRIMARY KEY, svc INTEGER)")


def register_task(key, label, stype="chat"):
    """App 在 init 时调用;幂等。"""
    with _lock:
        _reg[key] = (label, stype)
    db.dbq(db.COMMON_DB, "INSERT OR IGNORE INTO ai_tasks(k) VALUES(?)", (key,))


def task_list():
    """已注册任务:[(key, label, stype, svc_id, svc_name)]。"""
    names = {s["id"]: s["name"] for s in svc_list()}
    m = {r[0]: r[1] for r in db.dbq(db.COMMON_DB, "SELECT k,svc FROM ai_tasks")}
    out = []
    with _lock:
        items = list(_reg.items())
    for k, (label, stype) in items:
        sid = m.get(k)
        out.append((k, label, stype, sid, names.get(sid, "") if sid else ""))
    return out


def task_stype(key):
    with _lock:
        return _reg.get(key, (key, "chat"))[1]


def svc_list(stype=None, enabled_only=False):
    out = []
    for r in db.dbq(db.COMMON_DB, "SELECT " + ",".join(_COLS) + " FROM ai_services ORDER BY id"):
        d = dict(zip(_COLS, r))
        if stype and d["stype"] != stype:
            continue
        if enabled_only and not d["enabled"]:
            continue
        out.append(d)
    return out


def svc_get(sid):
    try:
        sid = int(sid)
    except (TypeError, ValueError):
        return None
    r = db.dbq(db.COMMON_DB, "SELECT " + ",".join(_COLS) + " FROM ai_services WHERE id=?", (sid,))
    return dict(zip(_COLS, r[0])) if r else None


def svc_add(d):
    cols = [c for c in _COLS if c != "id"]
    vals = []
    for c in cols:
        v = d.get(c, "")
        if c == "ctx_window":
            v = int(v or 0)
        elif c == "enabled":
            v = 1 if v in (1, "1", True) else 0
        vals.append(v)
    db.dbq(db.COMMON_DB, "INSERT INTO ai_services(" + ",".join(cols) + ") VALUES("
           + ",".join("?" * len(cols)) + ")", vals)
    return db.dbq(db.COMMON_DB, "SELECT max(id) FROM ai_services")[0][0]


def svc_upd(sid, d):
    cols = [c for c in d if c in _COLS and c != "id"]
    if cols:
        db.dbq(db.COMMON_DB, "UPDATE ai_services SET " + ",".join(c + "=?" for c in cols)
               + " WHERE id=?", [d[c] for c in cols] + [sid])


def svc_del(sid):
    db.dbq(db.COMMON_DB, "DELETE FROM ai_services WHERE id=?", (sid,))
    db.dbq(db.COMMON_DB, "UPDATE ai_tasks SET svc=NULL WHERE svc=?", (sid,))


def task_svc(task):
    """任务 → 服务 dict;未分配/服务停用 → None。"""
    r = db.dbq(db.COMMON_DB, "SELECT svc FROM ai_tasks WHERE k=?", (task,))
    if not r or r[0][0] in (None, 0):
        return None
    s = svc_get(r[0][0])
    return s if (s and s["enabled"]) else None


def task_set(task, sid):
    db.dbq(db.COMMON_DB, "INSERT OR REPLACE INTO ai_tasks(k,svc) VALUES(?,?)",
           (task, int(sid) if sid else None))


def _inject_web(body, mode):
    mode = (mode or "").strip()
    if mode == "zhipu":
        body.setdefault("tools", []).append({"type": "web_search", "web_search": {"enable": True}})
    elif mode == "dashscope":
        body["enable_search"] = True
    elif mode == "openai":
        body.setdefault("tools", []).append({"type": "web_search"})
    elif mode == "kimi":
        body["use_search"] = True


def ai_post(session, payload, timeout=60, task=None, svc=None, web=False):
    """返回 requests.Response。task 或 svc 指定服务;都不传 → 旧 settings(兼容)。"""
    s = None
    if task:
        s = task_svc(task)
        if not s:
            raise RuntimeError("AI 任务未分配服务: %s" % task)
    s = s or svc
    if s:
        base = (s.get("base") or "").rstrip("/")
        key = s.get("api_key") or ""
        model = s.get("model") or ""
        wmode = s.get("web") or ""
    else:
        base = (db.get_setting("ai_base", "") or "").rstrip("/")
        key = db.get_setting("ai_api_key", "") or ""
        model = db.get_setting("ai_model", "") or ""
        wmode = db.get_setting("ai_web_mode", "") or ""
        if not base:
            raise RuntimeError("AI 未配置")
    body = dict(payload)
    body["model"] = model
    if web:
        _inject_web(body, wmode)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    return session.post(base + "/chat/completions", json=body, headers=headers, timeout=timeout)


def ai_embed(texts, task=None, svc=None, timeout=120):
    """向量化 → [[float,...]];服务须为 stype=embed。"""
    s = svc or task_svc(task or "")
    if not s:
        raise RuntimeError("AI 任务未分配服务: %s" % task)
    base = (s["base"] or "").rstrip("/")
    headers = {"Content-Type": "application/json"}
    if s.get("api_key"):
        headers["Authorization"] = "Bearer " + s["api_key"]
    r = requests.post(base + "/embeddings", json={"model": s["model"], "input": texts},
                      headers=headers, timeout=timeout)
    r.raise_for_status()
    return [d["embedding"] for d in r.json()["data"]]


def ai_svc_options(stype="chat"):
    return [(s["id"], s["name"]) for s in svc_list(stype=stype, enabled_only=True)]


def svc_test(sid):
    s = svc_get(sid)
    if not s:
        return False, "服务不存在"
    t0 = time.time()
    try:
        if s["stype"] == "embed":
            v = ai_embed(["测试"], svc=s, timeout=30)
            return True, "%.1fs · %d 维" % (time.time() - t0, len(v[0]))
        r = ai_post(requests.Session(),
                    {"messages": [{"role": "user", "content": "回复:OK"}], "max_tokens": 8},
                    30, svc=s)
        if r.status_code != 200:
            return False, "HTTP %d %s" % (r.status_code, r.text[:80])
        return True, "%.1fs" % (time.time() - t0)
    except Exception as e:
        return False, str(e)[:150]
