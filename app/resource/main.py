# -*- coding: utf-8 -*-
import json
import os
import shutil
import threading
import time
from datetime import datetime
from html import escape as esc
from urllib.parse import quote
from flask import Blueprint, redirect, request, send_file
from . import convert, indexer

M = None
log = None
RES_DB = INDEX_DIR = CACHE_DIR = LO_PROFILE = None
bp = Blueprint("resource", __name__)
TPP = 24
CONV_REFRESH = 5
_FKEYS = "fid name ext size mtime path subject pages conv idx err".split()
_SORTS = {"name_asc": ("name COLLATE NOCASE", "ASC"), "name_desc": ("name COLLATE NOCASE", "DESC"),
          "size_asc": ("size", "ASC"), "size_desc": ("size", "DESC"),
          "mtime_asc": ("mtime", "ASC"), "mtime_desc": ("mtime", "DESC")}
_SORT_LABELS = [("mtime_desc", "时间 ↓"), ("mtime_asc", "时间 ↑"),
                ("name_asc", "名称 ↑"), ("name_desc", "名称 ↓"),
                ("size_asc", "大小 ↑"), ("size_desc", "大小 ↓")]


def init(m, ast=None):
    global M, log, RES_DB, INDEX_DIR, CACHE_DIR, LO_PROFILE
    M = m
    RES_DB = os.path.join(m.DATA_DIR, "resource.db")
    INDEX_DIR = os.path.join(m.DATA_DIR, "index")
    CACHE_DIR = os.path.join(m.DATA_DIR, "cache")
    LO_PROFILE = os.path.join(m.DATA_DIR, "lo_profile")
    for d in (INDEX_DIR, CACHE_DIR, LO_PROFILE):
        os.makedirs(d, exist_ok=True)
    log = m._mklog("relay.resource", os.path.join(m.DATA_DIR, "resource.log"))
    _init_db()
    _sdefault("folders", json.dumps([os.path.join(m.BASE, "courseware")], ensure_ascii=False))
    _sdefault("subjects", json.dumps(["语文", "数学", "英语", "物理", "化学", "生物",
                                      "历史", "地理", "政治"], ensure_ascii=False))
    _sdefault("night_start", "23:30")
    _sdefault("night_end", "06:30")
    _sdefault("idle_index", "0")
    _sdefault("soffice_path", "")
    try:
        fd = json.loads(sget("folders"))[0]
    except Exception:
        fd = None
    if fd and not fd.startswith("\\\\"):
        try:
            os.makedirs(fd, exist_ok=True)
        except OSError:
            pass
    S = {"dbq": m.dbq, "DB": RES_DB, "log": log, "sget": sget, "sset": sset, "api": m,
         "AST": ast, "CACHE_DIR": CACHE_DIR, "INDEX_DIR": INDEX_DIR,
         "LO_PROFILE": LO_PROFILE,
         "NOWIN": getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0)}
    convert.setup(S)
    indexer.setup(S, {"enqueue": convert.enqueue, "wait_ready": convert.wait_ready,
                      "ready": convert.ready})


def _init_db():
    M.dbq(RES_DB, """CREATE TABLE IF NOT EXISTS files(
        fid TEXT PRIMARY KEY, name TEXT, ext TEXT, size INTEGER, mtime REAL,
        path TEXT, subject TEXT, pages INTEGER DEFAULT 0,
        conv TEXT DEFAULT 'none', idx TEXT DEFAULT 'pending', err TEXT DEFAULT '')""")
    M.dbq(RES_DB, "CREATE TABLE IF NOT EXISTS kw(fid TEXT, kw TEXT)")
    M.dbq(RES_DB, """CREATE TABLE IF NOT EXISTS progress(
        user TEXT, fid TEXT, page INTEGER DEFAULT 1, scale REAL DEFAULT 1,
        pan_x REAL DEFAULT 0, pan_y REAL DEFAULT 0, ts REAL,
        PRIMARY KEY(user, fid))""")
    M.dbq(RES_DB, "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")


def sget(k, d=""):
    r = M.dbq(RES_DB, "SELECT value FROM settings WHERE key=?", (k,))
    return r[0][0] if r else d


def sset(k, v):
    M.dbq(RES_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))


def _sdefault(k, v):
    if not M.dbq(RES_DB, "SELECT value FROM settings WHERE key=?", (k,)):
        sset(k, v)


def frow(fid):
    r = M.dbq(RES_DB, "SELECT fid,name,ext,size,mtime,path,subject,pages,conv,idx,err "
                      "FROM files WHERE fid=?", (fid,))
    return dict(zip(_FKEYS, r[0])) if r else None


def human(n):
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%dB" % n if unit == "B" else "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fGB" % n


def fmt_ts(t):
    try:
        return datetime.fromtimestamp(float(t)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


# ---- Hold:翻页/缩放 ----
def hold_get(u, fid):
    r = M.dbq(RES_DB, "SELECT page,scale,pan_x,pan_y FROM progress WHERE user=? AND fid=?",
              (u, fid))
    if r:
        return {"page": max(1, int(r[0][0] or 1)), "scale": float(r[0][1] or 1),
                "pan_x": float(r[0][2] or 0), "pan_y": float(r[0][3] or 0)}
    return {"page": 1, "scale": 1.0, "pan_x": 0.0, "pan_y": 0.0}


def hold_save(u, fid, page=None, scale=None, pan_x=None, pan_y=None):
    cur = hold_get(u, fid)
    if page is not None:
        cur["page"] = page
    if scale is not None:
        cur["scale"] = min(5.0, max(1.0, scale))
    if pan_x is not None:
        cur["pan_x"] = max(-20000.0, min(20000.0, pan_x))
    if pan_y is not None:
        cur["pan_y"] = max(-20000.0, min(20000.0, pan_y))
    M.dbq(RES_DB, "INSERT OR REPLACE INTO progress VALUES(?,?,?,?,?,?,?)",
          (u, fid, cur["page"], cur["scale"], cur["pan_x"], cur["pan_y"], time.time()))


# ---- 页面片段 ----
VSTYLE = ("<style>"
          ".stchip{display:inline-block;border-radius:10px;padding:2px 10px;font-size:13px;"
          "background:#e2e8f0;color:#334155}"
          ".stchip.done{background:#dcfce7;color:#166534}"
          ".stchip.run{background:#dbeafe;color:#1d4ed8}"
          ".stchip.pend{background:#fef3c7;color:#92400e}"
          ".pv{width:100%;border:1px solid #e2e8f0;border-radius:6px;margin:6px 0;display:block}"
          ".thumbs{display:flex;flex-wrap:wrap;gap:8px;margin:8px 0}"
          ".tcell{width:calc(25% - 6px);text-align:center;text-decoration:none;"
          "color:#4a5568;font-size:12px}"
          ".tcell img{width:100%;border:1px solid #cbd5e0;border-radius:4px;display:block}"
          ".navbtns{display:flex;gap:8px}.navbtns a{flex:1;margin:0}"
          ".srow{display:flex;gap:8px;align-items:center;margin:8px 0 6px}"
          ".srow input{flex:1;min-width:0;width:auto;border-radius:12px}"
          ".srow button{width:auto;flex:0 0 auto;padding:10px 18px;border-radius:12px;"
          "background:#2563eb;color:#fff;border:0}"
          ".mrow{display:flex;align-items:center;gap:8px;margin:2px 0 4px;flex-wrap:wrap}"
          ".mrow .rgt{margin-left:auto;display:flex;gap:8px;align-items:center}"
          ".mrow select{width:auto;padding:8px 10px;border-radius:10px}"
          ".pbars{margin:2px 0 4px}"
          ".pbrow{display:flex;align-items:center;gap:8px;margin:5px 0}"
          ".pblab{font-size:12px;color:#64748b;white-space:nowrap}"
          ".pbar{flex:1;height:5px;background:#e2e8f0;border-radius:999px;overflow:hidden}"
          ".pbar i{display:block;height:100%;border-radius:999px;background:#2563eb;"
          "width:0;transition:width .4s}"
          ".pbrow.cv .pbar i{background:#059669}"
          ".pbnum{font-size:12px;color:#64748b;white-space:nowrap;min-width:48px;"
          "text-align:right}"
          "</style>")

_IMG_JS = ("<script>(function(){"
           "var s=__S__,px=__PX__,py=__PY__,dr=false,lx=0,ly=0,t=null;"
           "var im=document.getElementById('im'),w=document.getElementById('w');"
           "function ap(){im.style.transform='translate('+px+'px,'+py+'px) scale('+s+')';}"
           "function cl(){var W=im.clientWidth,H=im.clientHeight;"
           "px=Math.min(0,Math.max(W*(1-s),px));py=Math.min(0,Math.max(H*(1-s),py));}"
           "function now(sync){var x=new XMLHttpRequest();"
           "x.open('POST','/resource/hold',!!sync);"
           "x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');"
           "x.send('fid=__FID__&page=1&scale='+s+'&pan_x='+px+'&pan_y='+py);}"
           "function sv(sync){if(t){clearTimeout(t);t=null;}"
           "if(sync){now(true);return;}"
           "t=setTimeout(function(){t=null;now();},400);}"
           "function z(f){s=Math.min(5,Math.max(1,s*f));cl();ap();sv();}"
           "function rs(){s=1;px=0;py=0;ap();sv();}"
           "function ds(x,y){dr=true;lx=x;ly=y;}"
           "function dm(x,y){if(!dr)return;px+=x-lx;py+=y-ly;lx=x;ly=y;cl();ap();}"
           "function de(){if(dr){dr=false;sv();}}"
           "w.addEventListener('touchstart',function(e){ds(e.touches[0].clientX,"
           "e.touches[0].clientY);},false);"
           "w.addEventListener('touchmove',function(e){e.preventDefault();"
           "dm(e.touches[0].clientX,e.touches[0].clientY);},false);"
           "w.addEventListener('touchend',de,false);"
           "w.addEventListener('mousedown',function(e){ds(e.clientX,e.clientY);},false);"
           "w.addEventListener('mousemove',function(e){if(dr)dm(e.clientX,e.clientY);},false);"
           "w.addEventListener('mouseup',de,false);w.addEventListener('mouseleave',de,false);"
           "document.addEventListener('visibilitychange',function(){"
           "if(document.hidden)sv(true);},false);"
           "window.addEventListener('pagehide',function(){sv(true);},false);"
           "var a=document.getElementById('zi');if(a)a.onclick=function(){z(1.3);return false;};"
           "var b=document.getElementById('zo');if(b)b.onclick=function(){z(1/1.3);return false;};"
           "var c=document.getElementById('zr');if(c)c.onclick=function(){rs();return false;};"
           "cl();ap();})();</script>")

_PPT_JS = ("<script>(function(){var x=0,y=0;"
           "document.addEventListener('touchstart',function(e){x=e.touches[0].clientX;"
           "y=e.touches[0].clientY;},false);"
           "document.addEventListener('touchend',function(e){"
           "var dx=e.changedTouches[0].clientX-x,dy=e.changedTouches[0].clientY-y;"
           "if((dx<-60||dy<-60)&&__NH__)location.href=__NU__;"
           "else if((dx>60||dy>60)&&__PH__)location.href=__PU__;},false);})();</script>")


def _shell(title, body, extra_head=""):
    u = M.current_user()
    js = M.hold_loc_js(u) if u else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{extra_head}{M.STYLE}"
            f"{M.ANIM_STYLE}{VSTYLE}<title>{esc(title)}</title></head><body>{body}"
            + js + "</body></html>")


# ---- 用户端进度(索引/转换) ----
def _prog():
    rows = M.dbq(RES_DB, "SELECT ext,conv,pages,idx FROM files")
    n = len(rows)
    ipend = 0
    ctotal = cdone = 0
    for ext, conv, pages, idx in rows:
        if idx == "pending":
            ipend += 1
        if ext in convert.IMG:
            continue
        ctotal += 1
        if conv == "ready" and int(pages or 0) > 0:
            cdone += 1

    def _mk(total, done):
        pct = int(done * 100 / total) if total else 100
        return {"total": total, "done": done, "pct": min(100, max(0, pct)),
                "txt": "%d/%d" % (done, total)}
    return {"idx": _mk(n, n - ipend), "conv": _mk(ctotal, cdone)}


def _bars_html(p):
    rows = ""
    if p["idx"]["total"] and p["idx"]["done"] < p["idx"]["total"]:
        rows += ("<div class='pbrow' id='pbrowidx'><span class='pblab'>索引</span>"
                 "<span class='pbar' id='pbidx'><i style='width:%d%%'></i></span>"
                 "<span class='pbnum' id='pbidxn'>%s</span></div>"
                 % (p["idx"]["pct"], esc(p["idx"]["txt"])))
    if p["conv"]["total"] and p["conv"]["done"] < p["conv"]["total"]:
        rows += ("<div class='pbrow cv' id='pbrowcv'><span class='pblab'>转换</span>"
                 "<span class='pbar' id='pbcv'><i style='width:%d%%'></i></span>"
                 "<span class='pbnum' id='pbcvn'>%s</span></div>"
                 % (p["conv"]["pct"], esc(p["conv"]["txt"])))
    if not rows:
        return ""
    return "<div class='pbars' id='pbars'>" + rows + "</div>"


_PROG_JS = ("<script>(function(){"
            "function up(){var x=new XMLHttpRequest();"
            "x.open('GET','/resource/progress',true);"
            "x.onload=function(){if(x.status!=200)return;"
            "try{var d=JSON.parse(x.responseText);}catch(e){return;}"
            "var act=false;"
            "function set(rid,bid,nid,o){var r=document.getElementById(rid);if(!r)return;"
            "if(o.total>0&&o.done<o.total){act=true;r.style.display='';"
            "document.getElementById(bid).firstChild.style.width=o.pct+'%';"
            "document.getElementById(nid).textContent=o.txt;}"
            "else{r.style.display='none';}}"
            "set('pbrowidx','pbidx','pbidxn',d.idx);"
            "set('pbrowcv','pbcv','pbcvn',d.conv);"
            "var q=document.querySelector('input[name=q]');"
            "if(!act&&!(q&&q.value))location.reload();"
            "};x.send();}"
            "if(document.getElementById('pbars'))setInterval(up,4000);})();</script>")


# ---- 路由 ----
@bp.route("/resource")
def res_list():
    u = M.current_user()
    if not u:
        return M.login_page()
    indexer.maybe_scan()
    M.hold_page("resource")
    q = request.args.get("q", "").strip()
    sort = request.args.get("sort", "mtime_desc")
    if sort not in _SORTS:
        sort = "mtime_desc"
    col, direc = _SORTS[sort]
    sql = "SELECT fid,name,ext,size,mtime,subject,conv,idx FROM files"
    args = []
    if q:
        like = "%" + q + "%"
        sql += (" WHERE name LIKE ? OR subject LIKE ? OR fid IN "
                "(SELECT DISTINCT fid FROM kw WHERE kw LIKE ?)")
        args = [like, like, like]
    sql += " ORDER BY " + col + " " + direc
    rows = M.dbq(RES_DB, sql, args)
    st, sttxt = indexer.indicator()
    items = ""
    for r in rows:
        chip = ""
        if r[6] == "failed":
            chip = "<span class='chip' style='background:#fed7d7;color:#c53030'>转换失败</span>"
        if r[5]:
            chip += "<span class='chip'>" + esc(r[5]) + "</span>"
        items += (f"<a class='litem' href='/resource/view/{r[0]}'>"
                  f"<div class='fname'>{esc(r[1])}"
                  f"<span class='chip'>{esc((r[2] or '').lstrip('.').upper())}</span>{chip}</div>"
                  f"<div class='fmeta'>{fmt_ts(r[4])} · {human(r[3])}</div></a>")
    if not rows:
        items = "<p class='tip'>没有匹配的文件</p>"
    opts = "".join("<option value='%s'%s>%s</option>"
                   % (v, " selected" if v == sort else "", lbl)
                   for v, lbl in _SORT_LABELS)
    srch = ("<form class='srow' method='get' action='/resource'>"
            f"<input name='q' value='{esc(q)}' placeholder='搜索课件'>"
            "<button type='submit'>搜索</button></form>"
            + (f"<p class='tip'>“{esc(q)}” · <a href='/resource'>清除</a></p>" if q else ""))
    meta = ("<form class='mrow' method='get' action='/resource'>"
            f"<input type='hidden' name='q' value='{esc(q)}'>"
            f"<span class='stchip {st}'>{sttxt}</span>"
            "<span class='rgt'>"
            "<a class='btn2' href='/resource'>刷新</a>"
            f"<select name='sort' onchange='this.form.submit()'>{opts}</select>"
            "</span></form>")
    body = (M.back_btn("/home") + "<h3>Resource</h3>" + srch + meta
            + _bars_html(_prog()) + items + M.REOPEN_TIP + M.FOOTER)
    return _shell("Resource", body + _PROG_JS)


@bp.route("/resource/progress")
def res_progress():
    if not M.current_user():
        return "", 204
    return json.dumps(_prog()), 200, {"Content-Type": "application/json"}


@bp.route("/resource/view/<fid>")
def res_view(fid):
    u = M.current_user()
    if not u:
        return M.login_page()
    row = frow(fid)
    if not row:
        return M.msg_page("文件不存在。", "/resource")
    ext = row["ext"]
    if ext in convert.IMG:
        prog = hold_get(u, fid)
        js = (_IMG_JS.replace("__S__", repr(prog["scale"]))
              .replace("__PX__", repr(prog["pan_x"]))
              .replace("__PY__", repr(prog["pan_y"]))
              .replace("__FID__", fid))
        body = (M.back_btn("/resource") + "<h3>" + esc(row["name"]) + "</h3>"
                "<p><button class='mini' id='zi'>放大</button> "
                "<button class='mini' id='zo'>缩小</button> "
                "<button class='mini' id='zr'>还原</button></p>"
                f"<div id='w' style='height:75vh;min-height:360px;overflow:hidden;"
                f"position:relative;background:#f4f6f8;border-radius:6px'>"
                f"<img id='im' src='/resource/raw/{fid}' draggable='false' "
                f"style='width:100%;display:block;transform-origin:0 0'></div>"
                + M.REOPEN_TIP + M.FOOTER + js)
        return _shell(row["name"], body)
    if row["conv"] == "failed" and request.args.get("retry") != "1":
        body = (M.back_btn("/resource") + "<h3>" + esc(row["name"]) + "</h3>"
                "<p class='err'>转换失败</p><pre>" + esc(row["err"] or "未知原因") + "</pre>"
                f"<a class='btn2' href='/resource/view/{fid}?retry=1'>重试</a>"
                + M.FOOTER)
        return _shell(row["name"], body)
    if not convert.ready(row):
        if request.args.get("retry") == "1":
            if ext in convert.OFFICE:
                M.dbq(RES_DB, "UPDATE files SET conv='none', err='' WHERE fid=?", (fid,))
            else:
                M.dbq(RES_DB, "UPDATE files SET pages=0, err='' WHERE fid=?", (fid,))
            convert.enqueue(row)
        vurl = "/resource/view/" + fid
        body = (M.back_btn("/resource") + "<h3>" + esc(row["name"]) + "</h3>"
                "<div class='fadein'><p class='queue'><span class='spinner'></span>正在准备"
                "<span class='dots'><i></i><i></i><i></i></span></p></div>"
                + M.FOOTER)
        return _shell(row["name"], body,
                      extra_head=f"<meta http-equiv='refresh' content='{CONV_REFRESH};url={vurl}'>")
    pages = int(row["pages"] or 0)
    prog = hold_get(u, fid)
    try:
        p = int(request.args.get("page", "") or prog["page"])
    except ValueError:
        p = prog["page"]
    p = max(1, min(pages, p))
    hold_save(u, fid, page=p)
    vurl = "/resource/view/" + fid
    if request.args.get("thumbs"):
        tpages = (pages + TPP - 1) // TPP
        try:
            tp = int(request.args.get("tp", "") or ((p - 1) // TPP + 1))
        except ValueError:
            tp = 1
        tp = max(1, min(tpages, tp))
        cells = ""
        for n in range((tp - 1) * TPP + 1, min(pages, tp * TPP) + 1):
            cells += (f"<a class='tcell' href='{vurl}?page={n}'>"
                      f"<img src='/resource/file/{fid}/thumb-{n:03d}.png' loading='lazy'>"
                      f"第 {n} 页</a>")
        nav = ""
        if tp > 1:
            nav += f"<a class='btn2' href='{vurl}?thumbs=1&amp;tp={tp-1}'>‹ 上一屏</a>"
        if tp < tpages:
            nav += f"<a class='btn2' href='{vurl}?thumbs=1&amp;tp={tp+1}'>下一屏 ›</a>"
        body = (M.back_btn("/resource") + "<h3>" + esc(row["name"]) + "</h3>"
                f"<p class='tip'>第 {tp}/{tpages} 屏 · "
                f"<a class='btn2' href='{vurl}?page={p}'>‹ 返回第 {p} 页</a></p>"
                f"<div class='rowline'><span>{nav}</span></div>"
                f"<div class='thumbs'>{cells}</div>"
                + M.FOOTER)
        return _shell(row["name"], body)
    prev = vurl + "?page=%d" % max(1, p - 1)
    nxt = vurl + "?page=%d" % min(pages, p + 1)
    jump = (f"<form method='get' action='{vurl}' style='display:inline'>"
            f"<input name='page' type='number' min='1' max='{pages}' value='{p}' "
            f"style='width:76px;display:inline-block;padding:4px'>"
            f"<button class='mini'>跳转</button></form>")
    body = (M.back_btn("/resource") + "<h3>" + esc(row["name"]) + "</h3>"
            "<div class='rowline'><span>"
            f"<a class='btn2' href='{prev}'>‹ 上一页</a> "
            f"<span class='tip'>第 {p}/{pages} 页</span> "
            f"<a class='btn2' href='{nxt}'>下一页 ›</a></span>"
            f"<span>{jump}"
            f"<a class='btn2' href='{vurl}?thumbs=1&amp;tp={(p-1)//TPP+1}'>缩略图</a></span></div>"
            f"<img class='pv' src='/resource/file/{fid}/page-{p:03d}.png'>"
            "<div class='navbtns'>"
            f"<a class='btn2' href='{prev}'>‹ 上一页</a>"
            f"<a class='btn2' href='{nxt}'>下一页 ›</a></div>"
            + M.REOPEN_TIP + M.FOOTER)
    if ext in (".ppt", ".pptx"):
        body += (_PPT_JS.replace("__NH__", "1" if p < pages else "0")
                 .replace("__NU__", '"' + nxt + '"')
                 .replace("__PH__", "1" if p > 1 else "0")
                 .replace("__PU__", '"' + prev + '"'))
    return _shell(row["name"], body)


def _send(path, mt, back):
    try:
        return send_file(path, mimetype=mt, conditional=True)
    except Exception:
        return M.msg_page("文件不存在或正在准备中。", back)


@bp.route("/resource/raw/<fid>")
def res_raw(fid):
    if not M.current_user():
        return M.login_page()
    row = frow(fid)
    if not row or row["ext"] not in convert.IMG:
        return M.msg_page("文件不存在。", "/resource")
    mt = "image/png" if row["ext"] == ".png" else "image/jpeg"
    return _send(row["path"], mt, "/resource")


@bp.route("/resource/file/<fid>/page-<int:n>.png")
def res_page(fid, n):
    if not M.current_user():
        return M.login_page()
    row = frow(fid)
    if not row or row["ext"] in convert.IMG:
        return M.msg_page("文件不存在。", "/resource")
    back = "/resource/view/" + fid
    if not (1 <= n <= int(row["pages"] or 0)):
        return M.msg_page("页码超出范围。", back)
    pf = os.path.join(CACHE_DIR, fid, "page-%03d.png" % n)
    if not os.path.exists(pf):
        with convert._rlock(fid):
            if not os.path.exists(pf):
                try:
                    src = row["path"] if row["ext"] == ".pdf" \
                        else os.path.join(CACHE_DIR, fid, "src.pdf")
                    m = convert.render_pdf(fid, src)
                    M.dbq(RES_DB, "UPDATE files SET pages=? WHERE fid=?", (m, fid))
                except Exception:
                    log.exception("按需渲染失败 fid=%s", fid)
                    return M.msg_page("页面渲染失败，请稍后重试。", back)
    return _send(pf, "image/png", back)


@bp.route("/resource/file/<fid>/thumb-<int:n>.png")
def res_thumb(fid, n):
    if not M.current_user():
        return M.login_page()
    tf = os.path.join(CACHE_DIR, fid, "thumb-%03d.png" % n)
    if not os.path.exists(tf):
        return M.msg_page("缩略图未生成。", "/resource/view/" + fid + "?page=%d" % n)
    return _send(tf, "image/png", "/resource/view/" + fid + "?page=%d" % n)


@bp.route("/resource/hold", methods=["POST"])
def res_hold():
    u = M.current_user()
    if not u:
        return "", 204
    fid = request.form.get("fid", "")
    if not frow(fid):
        return "", 204

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    def _i(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    hold_save(u, fid, page=_i(request.form.get("page")),
              scale=_f(request.form.get("scale")),
              pan_x=_f(request.form.get("pan_x")),
              pan_y=_f(request.form.get("pan_y")))
    return "", 204


# ---- 管理 ----
@bp.route("/admin/resource", methods=["GET", "POST"])
def admin_resource():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    act = request.form.get("act")
    try:
        if act == "save":
            folders = []
            for ln in request.form.get("folders", "").splitlines():
                ln = ln.strip()
                if ln and ln not in folders:
                    folders.append(ln)
            subjects = []
            for ln in request.form.get("subjects", "").replace("，", ",").replace("、", ",").split(","):
                ln = ln.strip()
                if ln and ln not in subjects:
                    subjects.append(ln)
            if not subjects:
                subjects = ["其他"]
            sset("folders", json.dumps(folders, ensure_ascii=False))
            sset("subjects", json.dumps(subjects, ensure_ascii=False))
            sset("night_start", request.form.get("ns", "23:30").strip() or "23:30")
            sset("night_end", request.form.get("ne", "06:30").strip() or "06:30")
            sset("idle_index", "1" if request.form.get("idle") == "1" else "0")
            sset("soffice_path", request.form.get("soffice", "").strip())
            for fd in folders:
                if not fd.startswith("\\\\"):
                    try:
                        os.makedirs(fd, exist_ok=True)
                    except OSError:
                        pass
            threading.Thread(target=indexer.scan_now, daemon=True).start()
            msg = "已保存"
        elif act == "scan":
            threading.Thread(target=indexer.scan_now, daemon=True).start()
            msg = "已扫描"
        elif act == "warm":
            n = 0
            for r in M.dbq(RES_DB, "SELECT fid,ext,pages,conv FROM files"):
                row = frow(r[0])
                if r[1] in convert.OFFICE and r[3] in ("none", "failed"):
                    M.dbq(RES_DB, "UPDATE files SET conv='queued' WHERE fid=?", (r[0],))
                    convert.enqueue(row)
                    n += 1
                elif r[1] == ".pdf" and int(r[2] or 0) <= 0:
                    convert.enqueue(row)
                    n += 1
            msg = "已入队 %d 个" % n
        elif act == "rebuild":
            for (fid,) in M.dbq(RES_DB, "SELECT fid FROM files"):
                try:
                    os.remove(os.path.join(INDEX_DIR, fid + ".json"))
                except OSError:
                    pass
            M.dbq(RES_DB, "UPDATE files SET idx='pending'")
            M.dbq(RES_DB, "DELETE FROM kw")
            msg = "已请求重建索引"
        elif act == "clearcache":
            for d in os.listdir(CACHE_DIR):
                shutil.rmtree(os.path.join(CACHE_DIR, d), ignore_errors=True)
            for r in M.dbq(RES_DB, "SELECT fid,ext FROM files"):
                conv = "none" if r[1] in convert.OFFICE else "ready"
                M.dbq(RES_DB, "UPDATE files SET pages=0, conv=? WHERE fid=?", (conv, r[0]))
            msg = "缓存已清空"
        elif act == "retry":
            row = frow(request.form.get("fid", ""))
            if row:
                if row["ext"] in convert.OFFICE:
                    M.dbq(RES_DB, "UPDATE files SET conv='none', err='' WHERE fid=?",
                          (row["fid"],))
                else:
                    M.dbq(RES_DB, "UPDATE files SET pages=0, err='' WHERE fid=?",
                          (row["fid"],))
                convert.enqueue(row)
                msg = "已入队"
    except Exception as e:
        msg = "操作失败：%s" % e
    st, sttxt = indexer.indicator()
    pend = M.dbq(RES_DB, "SELECT COUNT(*) FROM files WHERE idx='pending'")[0][0]
    cur = indexer._idx_state.get("current") or "—"
    soffice_ok = bool(convert.soffice_path())
    failed = M.dbq(RES_DB, "SELECT fid,name,err FROM files WHERE conv='failed' ORDER BY name")
    frows = "".join(
        f"<tr><td>{esc(r[1])}</td><td class='tip'>{esc(r[2] or '')[:120]}</td>"
        f"<td><form method='post' action='/admin/resource' style='display:inline'>"
        f"<input type='hidden' name='act' value='retry'>"
        f"<input type='hidden' name='fid' value='{r[0]}'>"
        f"<button class='mini'>重试</button></form></td></tr>"
        for r in failed)
    body = (M.back_btn("/admin") + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + f"<p>LibreOffice：<span class='stchip {'done' if soffice_ok else 'pend'}'>"
              f"{'就绪' if soffice_ok else '未找到'}</span> · "
              f"索引：<span class='stchip {st}'>{sttxt}</span> · 待索引 {pend} · {esc(cur)}</p>"
            + "<form method='post' action='/admin/resource'>"
              "<input type='hidden' name='act' value='save'>"
              "<h4>soffice.exe 路径</h4>"
              f"<input name='soffice' value='{esc(sget('soffice_path'))}' "
              f"placeholder='C:\\Program Files\\LibreOffice\\program\\soffice.exe'>"
              "<h4>课件文件夹（每行一个）</h4>"
              "<textarea name='folders' rows='4'>%s</textarea>"
              "<h4>学科列表（逗号分隔）</h4>"
              "<input name='subjects' value='%s'>"
              "<h4>索引时间窗</h4>"
              "<p>开始 <input name='ns' value='%s' style='width:90px;display:inline-block;padding:6px'> "
              "结束 <input name='ne' value='%s' style='width:90px;display:inline-block;padding:6px'>"
              "（HH:MM）</p>"
              "<label class='chk'><input type='checkbox' name='idle' value='1' %s>"
              "AI 空闲时更新索引</label>"
              "<button type='submit'>保存</button></form>"
            % (esc("\n".join(json.loads(sget("folders") or "[]"))),
               esc("，".join(json.loads(sget("subjects") or "[]"))),
               esc(sget("night_start")), esc(sget("night_end")),
               "checked" if sget("idle_index", "0") == "1" else "")
            + "<h4>操作</h4><p>"
              "<form method='post' action='/admin/resource' style='display:inline'>"
              "<input type='hidden' name='act' value='scan'><button class='mini'>扫描</button></form> "
              "<form method='post' action='/admin/resource' style='display:inline'>"
              "<input type='hidden' name='act' value='warm'><button class='mini'>预热转换</button></form> "
              "<form method='post' action='/admin/resource' style='display:inline'>"
              "<input type='hidden' name='act' value='rebuild'><button class='mini'>重建索引</button></form> "
              "<form method='post' action='/admin/resource' style='display:inline'>"
              "<input type='hidden' name='act' value='clearcache'><button class='mini'>清空缓存</button>"
              "</form></p>"
            + ("<h4>转换失败</h4><table border='1'><tr><th>文件</th><th>原因</th><th></th></tr>"
               + frows + "</table>" if failed else "")
            + "<p class='tip'><a href='/admin'>返回管理中心</a> · "
              "<a href='/resource'>打开 Resource</a></p>"
            + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}{VSTYLE}"
            f"<title>Resource</title></head><body><h3>Resource</h3>{body}</body></html>")


def start_background():
    convert.start()
    indexer.start()
