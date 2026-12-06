# -*- coding: utf-8 -*-
"""离线同步队列:远端不可达时暂存修改,恢复后自动合并写回。"""
import threading
import time

QUEUE_MAX_TRIES = 50
SYNC_INTERVAL = 60

M = None
log = None
_db_path = None
kv = None


def setup(m, logger, db_path, kvmod):
    global M, log, _db_path, kv
    M, log, _db_path, kv = m, logger, db_path, kvmod
    threading.Thread(target=_loop, daemon=True).start()


def _db(sql, args=()):
    return M.dbq(_db_path, sql, args)


def queue_op(subject, content):
    try:
        _db("INSERT OR REPLACE INTO pending_ops(subject,content,ts,tries,last_err) "
            "VALUES(?,?,?,0,'')", (subject, content[:20000], time.time()))
        log.info("离线入队 %s", subject)
    except Exception as e:
        log.warning("离线入队失败 %s %s", subject, e)


def count():
    try:
        return int(_db("SELECT COUNT(*) FROM pending_ops")[0][0])
    except Exception:
        return 0


def _drop_dead():
    try:
        for (s,) in _db("SELECT subject FROM pending_ops WHERE tries>=?",
                        (QUEUE_MAX_TRIES,)):
            _db("DELETE FROM pending_ops WHERE subject=?", (s,))
            log.warning("离线队列放弃 %s", s)
    except Exception:
        pass


def once():
    n = count()
    if not n:
        return
    key = "/kv/classworks-data-" + time.strftime("%Y%m%d")
    try:
        r = kv.kv_request("GET", key, timeout=10, _tries=0)
    except kv.TokenDead:
        return
    except Exception:
        return
    if r.status_code == 200:
        data = r.json() or {}
    elif r.status_code == 404:
        data = {"homework": {}, "attendance": {}}
    else:
        return
    hw = dict(data.get("homework") or {})
    ops = _db("SELECT subject, content FROM pending_ops ORDER BY ts")
    for subj, content in ops:
        entry = dict(hw.get(subj) or {})
        entry["content"] = content
        hw[subj] = entry
    data["homework"] = hw
    try:
        pr = kv.kv_request("POST", key, data)
    except Exception as e:
        _db("UPDATE pending_ops SET tries=tries+1, last_err=? WHERE 1=1", (str(e)[:120],))
        _drop_dead()
        return
    if pr.status_code in (200, 201):
        _db("DELETE FROM pending_ops")
        with kv._cache_lock:
            kv.CACHE.update({"ts": time.time(), "date": time.strftime("%Y%m%d"),
                             "data": data, "err": ""})
            kv._persist()
        kv.hooks["register_subjects"](list(hw.keys()))
        log.info("离线队列同步完成(%d 科)", len(ops))
    else:
        _db("UPDATE pending_ops SET tries=tries+1, last_err=? WHERE 1=1",
            ("HTTP %d" % pr.status_code,))
        _drop_dead()


def _loop():
    while True:
        time.sleep(SYNC_INTERVAL)
        try:
            once()
        except Exception:
            log.exception("sync loop")
