# -*- coding: utf-8 -*-
"""LibreOffice→PDF→PNG 渲染与转换队列。"""
import os
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path

try:
    import fitz
    HAVE_FITZ = True
except ImportError:
    fitz = None
    HAVE_FITZ = False

OFFICE = {".doc", ".docx", ".ppt", ".pptx"}
IMG = {".png", ".jpg", ".jpeg"}
EXTS = IMG | OFFICE | {".pdf"}

LO_TIMEOUT = 180

S = {}
_q = queue.Queue()
_qset, _qset_lock = set(), threading.Lock()
_rl_lock = threading.Lock()
_render_locks = {}


def setup(shared):
    global S
    S = shared


def soffice_path():
    p = (S["sget"]("soffice_path") or "").strip()
    if p and os.path.exists(p):
        return p
    for c in (r"C:\Program Files\LibreOffice\program\soffice.exe",
              r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"):
        if os.path.exists(c):
            return c
    return ""


def office_to_pdf(src, outdir):
    soffice = soffice_path()
    if not soffice:
        raise RuntimeError("未找到 soffice.exe")
    prof_uri = Path(S["LO_PROFILE"]).as_uri()
    for sub in ("user/config", "user/backup"):
        shutil.rmtree(os.path.join(S["LO_PROFILE"], sub), ignore_errors=True)
    cmd = [soffice, "--headless", "--nologo", "--invisible", "--nolockcheck",
           "--norestore", "-env:UserInstallation=" + prof_uri,
           "--convert-to", "pdf", "--outdir", outdir, src]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=S["NOWIN"])
    try:
        _out, err = proc.communicate(timeout=LO_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("LibreOffice 转换超时(%ds)" % LO_TIMEOUT)
    pdf = os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + ".pdf")
    if proc.returncode != 0 or not os.path.exists(pdf):
        raise RuntimeError("转换失败(code=%d)%s"
                           % (proc.returncode, (err or b"")[-200:].decode("gbk", "ignore")))
    return pdf


def render_pdf(fid, pdfsrc):
    if not HAVE_FITZ:
        raise RuntimeError("缺少 pymupdf")
    doc = fitz.open(pdfsrc)
    cdir = os.path.join(S["CACHE_DIR"], fid)
    os.makedirs(cdir, exist_ok=True)
    n = 0
    try:
        for i, page in enumerate(doc):
            try:
                w = float(page.rect.width) or 792.0
            except Exception:
                w = 792.0
            z = max(0.3, min(4.0, 1080 / w))
            page.get_pixmap(matrix=fitz.Matrix(z, z)).save(
                os.path.join(cdir, "page-%03d.png" % (i + 1)))
            zt = max(0.15, min(2.0, 160 / w))
            page.get_pixmap(matrix=fitz.Matrix(zt, zt)).save(
                os.path.join(cdir, "thumb-%03d.png" % (i + 1)))
            n += 1
    finally:
        doc.close()
    return n


def _rlock(fid):
    with _rl_lock:
        return _render_locks.setdefault(fid, threading.Lock())


def ready(row):
    if row["ext"] in IMG:
        return True
    return row["conv"] == "ready" and int(row["pages"] or 0) > 0


def enqueue(row):
    """入队转换/渲染。需要入队的两种情况:
    ① office 初次/重试(conv='none');
    ② PDF 尚未渲染出页(pages<=0,conv 可能为 'ready'/'failed'/'converting')。
    修复:原门控只认 conv=='none',而扫描时 PDF 即以 conv='ready'+pages=0 入库,
    导致 PDF 永不入队→索引 900s 超时标 failed,/resource/view 卡「正在准备」
    死循环,管理端预热/重试对 PDF 无效。"""
    fid = (row.get("fid") or "").strip() if isinstance(row, dict) else ""
    if not fid:
        return
    ext = (row.get("ext") or "").lower()
    conv = row.get("conv") or ""
    try:
        pages = int(row.get("pages") or 0)
    except (TypeError, ValueError):
        pages = 0
    if conv == "none" or (ext == ".pdf" and pages <= 0):
        S["dbq"](S["DB"], "UPDATE files SET conv='queued', err='' WHERE fid=?", (fid,))
        with _qset_lock:
            if fid not in _qset:
                _qset.add(fid)
                _q.put(fid)


def _conv_one(fid):
    r = S["dbq"](S["DB"], "SELECT fid,name,ext,path,conv FROM files WHERE fid=?", (fid,))
    if not r:
        return
    fid, name, ext, path, conv = r[0]
    try:
        if ext in OFFICE:
            S["dbq"](S["DB"], "UPDATE files SET conv='converting' WHERE fid=?", (fid,))
            cdir = os.path.join(S["CACHE_DIR"], fid)
            os.makedirs(cdir, exist_ok=True)
            pdf = office_to_pdf(path, cdir)
            try:
                shutil.copyfile(pdf, os.path.join(cdir, "src.pdf"))
            except OSError as e:
                S["log"].warning("src.pdf 落盘失败 %s:%s", fid, e)
            n = render_pdf(fid, pdf)
            S["dbq"](S["DB"], "UPDATE files SET conv='ready', pages=?, err='' WHERE fid=?",
                     (n, fid))
            S["log"].info("转换完成 %s(%d 页)", name, n)
        elif ext == ".pdf":
            n = render_pdf(fid, path)
            S["dbq"](S["DB"], "UPDATE files SET conv='ready', pages=?, err='' WHERE fid=?",
                     (n, fid))
            S["log"].info("渲染完成 %s(%d 页)", name, n)
    except Exception as e:
        S["log"].exception("转换失败 fid=%s", fid)
        S["dbq"](S["DB"], "UPDATE files SET conv='failed', err=? WHERE fid=?",
                 (str(e)[:300], fid))


def _loop():
    while True:
        fid = _q.get()
        try:
            _conv_one(fid)
        except Exception:
            S["log"].exception("conv loop %s", fid)
        finally:
            with _qset_lock:
                _qset.discard(fid)


def wait_ready(fid, timeout=900):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = S["dbq"](S["DB"], "SELECT conv,pages,ext FROM files WHERE fid=?", (fid,))
        if not r:
            return False
        conv, pages, ext = r[0]
        if conv == "failed":
            return False
        row = {"ext": ext, "conv": conv, "pages": pages}
        if ready(row):
            return True
        time.sleep(2)
    return False


def start():
    threading.Thread(target=_loop, daemon=True).start()
