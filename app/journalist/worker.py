# -*- coding: utf-8 -*-
"""后台循环:到期来源抓取 → AI/翻译队列排空 → 每小时清理(带引用计数的图片 GC)。"""
import json
import os
import threading
import time

from . import aiworker, core, sources


def cleanup():
    """过期文章删除 → 无引用且超过 1 天的图片删除 → 其余仍在引用的只告警。"""
    cut = time.time() - core.setting("j_keep_days", 30) * 86400
    if core.q("SELECT id FROM j_articles WHERE fetched<? AND pinned=0 LIMIT 1", (cut,)):
        core.q("DELETE FROM j_articles WHERE fetched<? AND pinned=0", (cut,))
        core.q("DELETE FROM j_progress WHERE aid NOT IN (SELECT id FROM j_articles)")
    refs = set()
    for im, lead in core.q("SELECT imgs,lead_img FROM j_articles"):
        if lead:
            refs.add(lead)
        for m in json.loads(im or "[]"):
            if m.get("local"):
                refs.add(m["local"])
    try:
        names = os.listdir(core.IMG_DIR)
    except OSError:
        return
    now, total = time.time(), 0
    for f in names:
        p = os.path.join(core.IMG_DIR, f)
        try:
            mt, sz = os.path.getmtime(p), os.path.getsize(p)
        except OSError:
            continue
        if f not in refs and now - mt > 86400:
            try:
                os.remove(p)
            except OSError:
                pass
            continue
        total += sz
    cap = core.setting("j_img_mb", 2048) << 20
    if total > cap:
        core.log.warning("Journalist 图片总量 %d MB 超过上限 %d MB", total >> 20, cap >> 20)


def _loop():
    time.sleep(8)
    last_clean = 0.0
    while True:
        try:
            now = time.time()
            if now - last_clean > 3600:
                cleanup()
                last_clean = now
            for sid, iv, lf in core.q("SELECT id,interval_min,last_fetch FROM j_sources WHERE enabled=1"):
                if now - float(lf or 0) < int(iv or 30) * 60:
                    continue
                core.q("UPDATE j_sources SET last_fetch=? WHERE id=?", (now, sid))
                try:
                    sources.fetch_source(sid)
                except Exception as e:
                    core.q("UPDATE j_sources SET n_err=n_err+1,last_err=? WHERE id=?", (str(e)[:160], sid))
                    core.log.warning("来源 %s 抓取失败: %s", sid, str(e)[:120])
                core.set_state(fetch="idle")
            while aiworker.ai_loop_once() == "ok":
                pass
        except Exception:
            core.log.exception("Journalist 后台循环异常")
            core.set_state(fetch="idle", ai="idle")
        time.sleep(30)


def fetch_now(sid):
    """管理页触发:立即抓一轮(线程)。"""
    def run():
        try:
            sources.fetch_source(sid)
        except Exception as e:
            core.q("UPDATE j_sources SET n_err=n_err+1,last_err=? WHERE id=?", (str(e)[:160], sid))
        core.set_state(fetch="idle")
    threading.Thread(target=run, daemon=True).start()


def start():
    threading.Thread(target=_loop, daemon=True).start()
