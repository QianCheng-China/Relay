# -*- coding: utf-8 -*-
"""扫描 / OCR / AI 索引(夜间窗口或 AI 空闲;始终让路 Assistant)。"""
import json
import os
import re
import threading
import time
from datetime import datetime

try:
    import winrt.windows.media.ocr as _wocr
    import winrt.windows.globalization as _wglob
    import winrt.windows.storage.streams as _wstreams
    import winrt.windows.graphics.imaging as _wgim
    HAVE_OCR = True
except ImportError:
    HAVE_OCR = False

S = {}
_hooks = {}
_ocr_engine, _ocr_tried = None, False
_idx_state = {"running": False, "yielding": False, "current": ""}
_scan_lock = threading.Lock()
_last_scan = [0.0]
AI_MIN_TEXT = 30
OCR_PAGE_CAP = 60
_KW_BLOCK = {"文件名", "内容摘录", "学科", "关键词", "关键词提取", "主题", "分析",
             "输出", "json", "学科名", "格式要求", "其他"}


def setup(shared, hooks):
    global S, _hooks
    S, _hooks = shared, hooks


def _db(sql, args=()):
    return S["dbq"](S["DB"], sql, args)


# ---- OCR ----
def _get_engine():
    global _ocr_engine, _ocr_tried
    if not HAVE_OCR:
        return None
    if _ocr_tried:
        return _ocr_engine
    _ocr_tried = True
    try:
        lang = _wglob.Language("zh-Hans-CN")
        _ocr_engine = (_wocr.OcrEngine.try_create_from_language(lang)
                       or _wocr.OcrEngine.try_create_from_user_profile_language())
    except Exception:
        _ocr_engine = None
    return _ocr_engine


def ocr_bytes(data):
    eng = _get_engine()
    if not eng or not data:
        return ""
    try:
        stream = _wstreams.InMemoryRandomAccessStream()
        w = _wstreams.DataWriter(stream)
        w.write_bytes(bytes(data))
        w.store_async().get()
        w.flush_async().get()
        w.detach_stream()
        stream.seek(0)
        dec = _wgim.BitmapDecoder.create_async(stream).get()
        bmp = dec.get_software_bitmap_async().get()
        res = eng.recognize_async(bmp).get()
        return (res.text or "").strip()
    except Exception as e:
        S["log"].warning("OCR 失败:%s", e)
        return ""


# ---- 扫描 ----
def _purge(fid):
    import shutil
    shutil.rmtree(os.path.join(S["CACHE_DIR"], fid), ignore_errors=True)
    try:
        os.remove(os.path.join(S["INDEX_DIR"], fid + ".json"))
    except OSError:
        pass
    _db("DELETE FROM kw WHERE fid=?", (fid,))


def _skip(fn):
    return fn.startswith("~$") or fn.lower().endswith(".tmp")


def _scan():
    from .convert import EXTS, OFFICE
    import hashlib
    seen = {}
    try:
        folders = json.loads(S["sget"]("folders", "[]"))
    except Exception:
        folders = []
    for root in folders or []:
        if not os.path.isdir(root):
            continue
        for dp, _dn, fn in os.walk(root):
            for f in fn:
                ext = os.path.splitext(f)[1].lower()
                if ext not in EXTS or _skip(f):
                    continue
                p = os.path.join(dp, f)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                seen[p] = (st.st_mtime, st.st_size)
    old = {r[1]: r for r in _db("SELECT fid,path,mtime,size FROM files")}
    for p, (mt, sz) in seen.items():
        fid = hashlib.sha1(p.encode("utf-8")).hexdigest()[:16]
        ext = os.path.splitext(p)[1].lower()
        if p not in old:
            conv = "none" if ext in OFFICE else "ready"
            _db("INSERT OR REPLACE INTO files(fid,name,ext,size,mtime,path,subject,"
                "pages,conv,idx,err) VALUES(?,?,?,?,?,?,NULL,0,?,'pending','')",
                (fid, os.path.splitext(os.path.basename(p))[0], ext, sz, mt, p, conv))
            S["log"].info("新增 %s", p)
        else:
            o = old[p]
            if abs(o[2] - mt) > 1 or o[3] != sz:
                _purge(fid)
                conv = "none" if ext in OFFICE else "ready"
                _db("UPDATE files SET size=?,mtime=?,subject=NULL,pages=0,conv=?,"
                    "idx='pending',err='' WHERE fid=?", (sz, mt, conv, fid))
                S["log"].info("变更 %s", p)
    for p, o in old.items():
        if p not in seen:
            _purge(o[0])
            _db("DELETE FROM files WHERE fid=?", (o[0],))
            S["log"].info("移除 %s", p)


def scan_now():
    with _scan_lock:
        try:
            _scan()
        except Exception:
            S["log"].exception("scan")
        finally:
            _last_scan[0] = time.time()


def maybe_scan():
    if time.time() - _last_scan[0] > 60:
        threading.Thread(target=scan_now, daemon=True).start()


# ---- 文本提取 ----
def _pdf_text(src):
    from .convert import HAVE_FITZ, fitz
    if not HAVE_FITZ:
        return ""
    try:
        doc = fitz.open(src)
        try:
            return "\n".join(page.get_text() for page in doc)
        finally:
            doc.close()
    except Exception as e:
        S["log"].warning("PDF 文本提取失败 %s:%s", src, e)
        return ""


def _ocr_pages(fid, pages):
    out = []
    for n in range(1, min(int(pages or 0), OCR_PAGE_CAP) + 1):
        pf = os.path.join(S["CACHE_DIR"], fid, "page-%03d.png" % n)
        if os.path.exists(pf):
            try:
                with open(pf, "rb") as f:
                    out.append(ocr_bytes(f.read()))
            except OSError:
                pass
    return "\n".join(out)


# ---- AI 总结 ----
def _ai_idle():
    ast = S.get("AST")
    if not ast:
        return True
    try:
        st = ast.ai_busy_state()
        return st["waiting"] < 8 and st["active"] < max(1, st["limit"] // 2)
    except Exception:
        return True


def _clean_kws(kws):
    out = []
    for k in kws or []:
        k = str(k).strip()
        if not k or k in _KW_BLOCK or k.lower() in _KW_BLOCK:
            continue
        if k not in out:
            out.append(k)
    return out[:8]


def _ai_summary(name, text):
    import requests as http
    try:
        subjects = json.loads(S["sget"]("subjects", '["其他"]'))
    except Exception:
        subjects = ["其他"]
    prompt = ("以下是课件文件信息，请判断学科并提取关键词/主题。\n"
              "文件名：" + name + "\n可选学科：" + "、".join(subjects) + "\n"
              "内容摘录：\n" + text[:4000] +
              '\n只输出 JSON：{"subject":"学科名或 其他","keywords":["关键词",…]}，'
              "keywords 最多 8 个，每个不超过 10 字。"
              "keywords 必须取自内容本身的具体概念，"
              "严禁复述提示词字段名（文件名/内容摘录/学科/关键词/主题/分析等）。")
    payload = {"model": S["api"].AI_MODEL,
               "messages": [{"role": "system", "content": "你是文档分析器。只输出 JSON。"},
                            {"role": "user", "content": prompt}],
               "max_tokens": 200, "temperature": 0.2}
    for _ in range(2):
        try:
            r = S["api"].ai_post(http.Session(), payload, 60)
            r.raise_for_status()
            content = (r.json().get("choices") or [{}])[0].get("message", {}).get("content", "")
            obj = json.loads(re.search(r"\{.*\}", content, re.S).group(0))
            sub = str(obj.get("subject") or "其他").strip()
            if sub not in subjects and sub != "其他":
                sub = "其他"
            return sub, _clean_kws(obj.get("keywords"))
        except Exception as e:
            S["log"].warning("AI 总结失败 %s:%s", name, e)
            time.sleep(2)
    return None


# ---- 索引器 ----
def _hhmm(v, dflt):
    try:
        h, m = str(v).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return dflt


def _in_night():
    a = _hhmm(S["sget"]("night_start", "23:30"), 1410)
    b = _hhmm(S["sget"]("night_end", "06:30"), 390)
    now = datetime.now()
    cur = now.hour * 60 + now.minute
    return (a <= cur < b) if a <= b else (cur >= a or cur < b)


def _should_index():
    if S["sget"]("idle_index", "0") == "1" and _ai_idle():
        return True
    return _in_night()


def _index_one(fid):
    r = _db("SELECT fid,name,ext,path,pages FROM files WHERE fid=?", (fid,))
    if not r:
        return
    _fid, name, ext, path, pages = r[0]
    text = ""
    try:
        if ext in {".png", ".jpg", ".jpeg"}:
            with open(path, "rb") as f:
                text = ocr_bytes(f.read())
        else:
            # 修复:row 必须带 fid(原缺失导致 enqueue KeyError,索引永远失败)
            cr = _db("SELECT conv FROM files WHERE fid=?", (fid,))
            row = {"fid": fid, "ext": ext, "path": path, "pages": pages,
                   "conv": cr[0][0] if cr else "none"}
            if not _hooks["ready"](row):
                _hooks["enqueue"](row)
            if not _hooks["wait_ready"](fid):
                _db("UPDATE files SET idx='failed', err='转换未就绪' WHERE fid=?", (fid,))
                return
            pages = _db("SELECT pages FROM files WHERE fid=?", (fid,))[0][0]
            src = path if ext == ".pdf" else os.path.join(S["CACHE_DIR"], fid, "src.pdf")
            text = _pdf_text(src)
            if len(text.strip()) < 100:
                text += "\n" + _ocr_pages(fid, pages)
    except Exception as e:
        S["log"].exception("文本提取失败 fid=%s", fid)
        _db("UPDATE files SET idx='failed', err=? WHERE fid=?", ("提取失败：" + str(e)[:120], fid))
        return
    if len(text.strip()) < AI_MIN_TEXT:
        _db("UPDATE files SET idx='text_only', err='无可提取文本' WHERE fid=?", (fid,))
        return
    while S.get("AST") and not _ai_idle():
        _idx_state["yielding"] = True
        time.sleep(30)
    _idx_state["yielding"] = False
    sub, kws = _ai_summary(name, text)
    if sub is None:
        _db("UPDATE files SET idx='text_only', err='AI 总结失败' WHERE fid=?", (fid,))
        return
    obj = {"name": name, "path": path, "ext": ext, "subject": sub,
           "keywords": kws, "text": text[:20000], "ts": time.time()}
    with open(os.path.join(S["INDEX_DIR"], fid + ".json"), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    _db("DELETE FROM kw WHERE fid=?", (fid,))
    for k in kws:
        _db("INSERT INTO kw(fid,kw) VALUES(?,?)", (fid, k))
    _db("UPDATE files SET idx='done', subject=?, err='' WHERE fid=?", (sub, fid))
    S["log"].info("索引完成 %s · %s · %s", name, sub, ",".join(kws))


def _loop():
    while True:
        try:
            if not _should_index():
                _idx_state["running"] = False
                time.sleep(30)
                continue
            r = _db("SELECT fid FROM files WHERE idx='pending' ORDER BY rowid LIMIT 1")
            if not r:
                _idx_state["running"] = False
                time.sleep(20)
                continue
            if S.get("AST") and not _ai_idle():
                _idx_state["running"] = False
                _idx_state["yielding"] = True
                time.sleep(30)
                continue
            _idx_state["yielding"] = False
            _idx_state["running"] = True
            fid = r[0][0]
            nm = _db("SELECT name FROM files WHERE fid=?", (fid,))
            _idx_state["current"] = nm[0][0] if nm else fid
            _index_one(fid)
            _idx_state["running"] = False
            time.sleep(2)
        except Exception:
            S["log"].exception("indexer loop")
            _idx_state["running"] = False
            time.sleep(15)


def indicator():
    try:
        pend = _db("SELECT COUNT(*) FROM files WHERE idx='pending'")[0][0]
    except Exception:
        pend = 0
    if _idx_state["running"] and pend > 0:
        return "run", "索引进行中"
    if pend > 0:
        return "pend", "索引挂起"
    return "done", "索引完成"


def start():
    threading.Thread(target=_loop, daemon=True).start()

    def _scan_loop():
        while True:
            scan_now()
            time.sleep(300)
    threading.Thread(target=_scan_loop, daemon=True).start()
    threading.Thread(target=lambda: (time.sleep(1), scan_now()), daemon=True).start()
    S["log"].info("Resource 后台线程已启动")
