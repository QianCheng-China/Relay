# -*- coding: utf-8 -*-
"""词典导入/查询/历史。"""
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from . import mobi

M = None
log = None
DB = SRC = None
_import_lock = threading.Lock()
_imp = {"state": "idle", "book": "", "count": 0, "err": "", "ts": 0.0}
IMPORT_COMMIT = 2000
HIST_KEEP = 10            # 最近查询保留的不同词条数


def setup(m, logger, db_path, src_dir):
    global M, log, DB, SRC
    M, log, DB, SRC = m, logger, db_path, src_dir


def state():
    with _import_lock:
        return dict(_imp)


def _set(**kw):
    with _import_lock:
        _imp.update(kw)
        _imp["ts"] = time.time()


def _norm(hw):
    return re.sub(r"\s+", " ", hw).strip().lower()


def _import_one(path):
    name = os.path.splitext(os.path.basename(path))[0]
    _set(state="running", book=name, count=0, err="")
    try:
        html = mobi.extract_text(path)
        entries = mobi.parse_entries(html)
        if len(entries) < mobi.MIN_ENTRIES:
            dump = os.path.join(SRC, "..", "last_extract_%s.html" % name)
            try:
                with open(dump, "w", encoding="utf-8", errors="ignore") as f:
                    f.write(html[:200000])
                dump_name = os.path.basename(dump)
            except OSError:
                dump_name = "(写入失败)"
            raise ValueError("仅解析出 %d 个词条，样例:%s" % (len(entries), dump_name))
        conn = sqlite3.connect(DB, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            conn.execute("DELETE FROM entries WHERE book_id IN "
                         "(SELECT book_id FROM books WHERE name=?)", (name,))
            conn.execute("DELETE FROM books WHERE name=?", (name,))
            cur = conn.execute("INSERT INTO books(name, entries, imported_at) VALUES(?,0,?)",
                               (name, datetime.now().strftime("%Y-%m-%d %H:%M")))
            book_id = cur.lastrowid
            batch = []
            for hw, body in entries:
                batch.append((book_id, hw, _norm(hw), body))
                if len(batch) >= IMPORT_COMMIT:
                    conn.executemany("INSERT INTO entries VALUES(?,?,?,?)", batch)
                    batch = []
            if batch:
                conn.executemany("INSERT INTO entries VALUES(?,?,?,?)", batch)
            conn.execute("UPDATE books SET entries=? WHERE book_id=?", (len(entries), book_id))
            conn.commit()
        finally:
            conn.close()
        _set(state="done", book=name, count=len(entries), err="")
        log.info("词典导入完成 %s:%d", name, len(entries))
    except Exception as e:
        log.exception("词典导入失败 %s", path)
        _set(state="error", book=name, err=str(e)[:300])


def scan_files(force=False):
    existing = set()
    try:
        existing = {r[0] for r in M.dbq(DB, "SELECT name FROM books")}
    except Exception:
        pass
    todo = []
    try:
        names = sorted(os.listdir(SRC))
    except OSError:
        return todo
    for fn in names:
        p = os.path.join(SRC, fn)
        if os.path.splitext(fn)[1].lower() not in mobi.SRC_EXTS or not os.path.isfile(p):
            continue
        if not force and os.path.splitext(fn)[0] in existing:
            continue
        todo.append(p)
    return todo


def import_async(paths, force=False):
    def _w():
        for p in paths:
            _import_one(p)
    threading.Thread(target=_w, daemon=True).start()


_BASE = ("SELECT e.headword, e.content_html, b.name FROM entries e "
         "JOIN books b ON b.book_id=e.book_id WHERE ")


def search(q, cap=20, book_ids=None):
    """cap:每次返回条数;book_ids:限定查询的词典 id 列表(None=全部)。"""
    norm = _norm(q)
    if not norm or cap <= 0:
        return []
    if book_ids:
        bclause = " e.book_id IN (%s) AND " % ",".join("?" for _ in book_ids)
        bargs = list(book_ids)
    else:
        bclause = ""
        bargs = []
    out = []

    def _q(where, args):
        n = cap - len(out)
        if n <= 0:
            return
        sql = _BASE + bclause + where + " LIMIT %d" % n
        for hw, body, book in M.dbq(DB, sql, tuple(bargs + list(args))):
            out.append((hw, body, book))

    _q("e.headword_norm=?", (norm,))
    if len(out) < cap:
        _q("e.headword_norm LIKE ? AND e.headword_norm<>?", (norm + "%", norm))
    if len(out) < cap:
        _q("e.headword_norm LIKE ? AND e.headword_norm NOT LIKE ? AND e.headword_norm<>?",
           ("%" + norm + "%", norm + "%", norm))
    return out


def hist_add(u, q):
    """记录一次查询。同词只保留一条:先删旧记录再插入,时间戳=最近一次;
    最后按时间裁到 HIST_KEEP 条。大小写不敏感(与检索一致)。"""
    q = re.sub(r"\s+", " ", str(q or "")).strip()[:60]
    if not q:
        return
    try:
        M.dbq(DB, "DELETE FROM history WHERE user=? AND q=? COLLATE NOCASE", (u, q))
        M.dbq(DB, "INSERT INTO history(user,q,ts) VALUES(?,?,?)", (u, q, time.time()))
        M.dbq(DB, "DELETE FROM history WHERE user=? AND rowid NOT IN "
                  "(SELECT rowid FROM history WHERE user=? ORDER BY ts DESC LIMIT %d)"
                  % HIST_KEEP, (u, u))
    except Exception:
        pass


def hist_list(u):
    """最近查询,每个词只出现一次(旧库里的重复词按最近一次合并)。"""
    try:
        return [r[0] for r in M.dbq(DB, "SELECT q FROM history WHERE user=? "
                                      "GROUP BY q COLLATE NOCASE "
                                      "ORDER BY MAX(ts) DESC LIMIT %d" % HIST_KEEP,
                                   (u,))]
    except Exception:
        return []
