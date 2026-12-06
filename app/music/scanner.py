# -*- coding: utf-8 -*-
"""音频目录扫描与 mutagen 元数据(可选依赖)。"""
import hashlib
import json
import os
import threading
import time

S = {}
try:
    import mutagen as _mg
    HAVE_MUTAGEN = True
except ImportError:
    _mg = None
    HAVE_MUTAGEN = False

MUSIC_EXTS = (".mp3", ".m4a", ".wav", ".ogg")
_scan_lock = threading.Lock()
_last_scan = [0.0]


def setup(api, log, db_path, sget):
    global S
    S = {"api": api, "log": log, "db": db_path, "sget": sget}


def _db(sql, args=()):
    return S["api"].dbq(S["db"], sql, args)


def read_meta(path):
    if not HAVE_MUTAGEN:
        return "", "", None
    try:
        f = _mg.File(path, easy=True)
        if f is None:
            return "", "", None
        tags = f.tags or {}
        title = (tags.get("title") or [""])[0] if tags.get("title") else ""
        artist = (tags.get("artist") or [""])[0] if tags.get("artist") else ""
        secs = float(f.info.length) if f.info is not None and \
            getattr(f.info, "length", None) else None
        return str(title).strip(), str(artist).strip(), secs
    except Exception:
        return "", "", None


def fid_of(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:16]


def _scan():
    try:
        folders = json.loads(S["sget"]("folders", "[]"))
    except Exception:
        folders = []
    seen = {}
    for root in folders or []:
        if not os.path.isdir(root):
            continue
        for dp, _dn, fn in os.walk(root):
            for f in fn:
                ext = os.path.splitext(f)[1].lower()
                if ext not in MUSIC_EXTS or f.startswith("~$") or f.startswith("."):
                    continue
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                seen[p] = (st.st_mtime, st.st_size)
    old = {r[1]: r for r in _db("SELECT fid,path,mtime,size FROM files")}
    for p, (mt, sz) in seen.items():
        fid = fid_of(p)
        ext = os.path.splitext(p)[1].lower()
        if p not in old:
            title, artist, secs = read_meta(p)
            _db("INSERT INTO files(fid,name,title,artist,path,ext,size,mtime,seconds) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (fid, os.path.basename(p), title, artist, p, ext, sz, mt, secs))
        elif abs(old[p][2] - mt) > 1 or old[p][3] != sz:
            title, artist, secs = read_meta(p)
            _db("UPDATE files SET name=?,title=?,artist=?,path=?,size=?,mtime=?,seconds=? "
                "WHERE fid=?",
                (os.path.basename(p), title, artist, p, sz, mt, secs, fid))
    for p, o in old.items():
        if p not in seen:
            _db("DELETE FROM files WHERE fid=?", (o[0],))
            _db("DELETE FROM progress WHERE fid=?", (o[0],))


def scan_now():
    with _scan_lock:
        try:
            _scan()
        except Exception:
            S["log"].exception("scan")
        finally:
            _last_scan[0] = time.time()


def start():
    def _loop():
        while True:
            scan_now()
            time.sleep(300)
    threading.Thread(target=_loop, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(1), scan_now()), daemon=True).start()
    S["log"].info("Music 后台扫描已启动(mutagen:%s)", "开" if HAVE_MUTAGEN else "未安装")
