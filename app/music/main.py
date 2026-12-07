# -*- coding: utf-8 -*-
import json
import os
import threading
import time
from html import escape as esc
from urllib.parse import quote
from flask import Blueprint, redirect, request, send_file

from . import scanner

M = None
log = None
MUSIC_DB = None
bp = Blueprint("music", __name__)
MIME = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav", "ogg": "audio/ogg"}
PAGE_SIZE = 100
HOLD_GAP = 10
TICK_SEND = 4
_SORT_SQL = " ORDER BY COALESCE(NULLIF(title,''), name) COLLATE NOCASE, name COLLATE NOCASE"


def init(m, ast=None):
    global M, log, MUSIC_DB
    M = m
    MUSIC_DB = os.path.join(m.DATA_DIR, "music.db")
    log = m._mklog("relay.music", os.path.join(m.DATA_DIR, "music.log"))
    _init_db()
    _sdefault("folders", json.dumps([os.path.join(m.BASE, "music")], ensure_ascii=False))
    try:
        fd = json.loads(sget("folders"))[0]
    except Exception:
        fd = None
    if fd and not fd.startswith("\\\\"):
        try:
            os.makedirs(fd, exist_ok=True)
        except OSError:
            pass
    scanner.setup(M, log, MUSIC_DB, sget)


def _init_db():
    M.dbq(MUSIC_DB, """CREATE TABLE IF NOT EXISTS files(
        fid TEXT PRIMARY KEY, name TEXT, title TEXT DEFAULT '',
        artist TEXT DEFAULT '', path TEXT, ext TEXT, size INTEGER,
        mtime REAL, seconds REAL)""")
    M.dbq(MUSIC_DB, """CREATE TABLE IF NOT EXISTS progress(
        user TEXT, fid TEXT, progress REAL DEFAULT 0, ts REAL,
        PRIMARY KEY(user, fid))""")
    M.dbq(MUSIC_DB, "CREATE TABLE IF NOT EXISTS prefs(user TEXT PRIMARY KEY, "
                    "autoplay INTEGER DEFAULT 1)")
    M.dbq(MUSIC_DB, "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")


def sget(k, d=""):
    r = M.dbq(MUSIC_DB, "SELECT value FROM settings WHERE key=?", (k,))
    return r[0][0] if r else d


def sset(k, v):
    M.dbq(MUSIC_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))


def _sdefault(k, v):
    if not M.dbq(MUSIC_DB, "SELECT value FROM settings WHERE key=?", (k,)):
        sset(k, v)


def human(n):
    n = int(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%dB" % n if unit == "B" else "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fGB" % n


def fmt_len(sec):
    try:
        sec = int(float(sec))
    except (TypeError, ValueError):
        return ""
    return "%d:%02d" % (sec // 60, sec % 60)


def hold_get(u, fid):
    try:
        r = M.dbq(MUSIC_DB, "SELECT progress FROM progress WHERE user=? AND fid=?", (u, fid))
        return max(0.0, float(r[0][0])) if r else 0.0
    except Exception:
        return 0.0


def hold_save(u, fid, progress):
    M.dbq(MUSIC_DB, "INSERT OR REPLACE INTO progress VALUES(?,?,?,?)",
          (u, fid, max(0.0, min(86400.0, progress)), time.time()))


def autoplay_get(u):
    try:
        r = M.dbq(MUSIC_DB, "SELECT autoplay FROM prefs WHERE user=?", (u,))
        return (int(r[0][0]) == 1) if r else True
    except Exception:
        return True


def autoplay_set(u, on):
    M.dbq(MUSIC_DB, "INSERT OR REPLACE INTO prefs(user,autoplay) VALUES(?,?)",
          (u, 1 if on else 0))


MUSIC_STYLE = ("<style>"
               ".navbtns{display:flex;gap:8px}.navbtns a,.navbtns form{flex:1}"
               ".navbtns .btn2{margin:0}"
               ".plname{font-size:22px;font-weight:bold;color:#1a202c;word-break:break-all}"
               ".plartist{font-size:15px;color:#718096;margin:2px 0 10px}"
               "audio{width:100%;margin:6px 0}"
               ".swline{display:flex;justify-content:space-between;align-items:center;"
               "margin:10px 0;flex-wrap:wrap}</style>")


def _shell(title, body):
    u = M.current_user()
    js = M.hold_loc_js(u) if u else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}"
            f"{M.ANIM_STYLE}{MUSIC_STYLE}<title>{esc(title)}</title></head><body>{body}"
            + js + "</body></html>")


@bp.route("/music")
def music_list():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("music")
    q = request.args.get("q", "").strip()
    try:
        page = max(1, int(request.args.get("page", "") or 1))
    except ValueError:
        page = 1
    where, args = "", []
    if q:
        like = "%" + q + "%"
        where = " WHERE title LIKE ? OR name LIKE ? OR artist LIKE ?"
        args = [like, like, like]
    try:
        total = int(M.dbq(MUSIC_DB, "SELECT COUNT(*) FROM files" + where, args)[0][0])
        totsec = M.dbq(MUSIC_DB, "SELECT IFNULL(SUM(seconds),0) FROM files" + where,
                       args)[0][0] or 0
        rows = M.dbq(MUSIC_DB, "SELECT fid,title,artist,name,ext,size,seconds FROM files"
                     + where + _SORT_SQL + " LIMIT ? OFFSET ?",
                     args + [PAGE_SIZE, (page - 1) * PAGE_SIZE])
    except Exception:
        log.exception("music list")
        total, totsec, rows = 0, 0, []
    items = ""
    for fid, title, artist, name, ext, size, secs in rows:
        disp = title or os.path.splitext(name or "")[0]
        bits = []
        if artist:
            bits.append(str(artist))
        if secs:
            bits.append(fmt_len(secs))
        bits.append(human(size))
        chip = ("<span class='chip'>%s</span>"
                % esc(str(ext).lstrip(".").upper())) if ext else ""
        items += (f"<a class='litem' href='/music/play/{esc(fid)}'>"
                  f"<div class='fname'>{esc(disp)}{chip}</div>"
                  f"<div class='fmeta'>{esc(' · '.join(bits))}</div></a>")
    if not rows:
        items = "<p class='tip'>没有匹配的音频</p>"
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    pager = ""
    if pages > 1:
        pager = "<div class='rowline'><span>第 %d / %d 页</span><span>" % (page, pages)
        if page > 1:
            pager += "<a class='btn2' href='/music?q=%s&amp;page=%d'>‹ 上一页</a>" % (
                quote(q, safe=""), page - 1)
        if page < pages:
            pager += "<a class='btn2' href='/music?q=%s&amp;page=%d'>下一页 ›</a>" % (
                quote(q, safe=""), page + 1)
        pager += "</span></div>"
    hours, mins = int(totsec // 3600), int(totsec % 3600 // 60)
    sumline = "共 %d 首" % total + (" · 总时长 %d 小时 %d 分" % (hours, mins) if total else "")
    body = (M.back_btn("/home") + "<h3>Music</h3>"
            "<form method='get' action='/music' style='display:flex;gap:6px'>"
            f"<input name='q' value='{esc(q)}' placeholder='搜索' "
            "style='flex:1;min-width:0'>"
            "<button type='submit' style='width:auto;flex:0 0 auto;min-width:96px;"
            "white-space:nowrap;padding:10px 18px;border-radius:12px;"
            "background:#2563eb;color:#fff;border:0'>搜索</button></form>"
            + (f"<p class='tip'>“{esc(q)}” · <a href='/music'>清除</a></p>" if q else "")
            + f"<p class='tip'>{esc(sumline)}</p>"
            + items + pager + M.REOPEN_TIP + M.FOOTER)
    return _shell("Music", body)


# 进度保存(白屏修复):原先 pause/ended/切后台/离开页面 4 处保存里有 3 处走
# 同步 XHR(open 第三参 true/false 误用与显式 false),冻结主线程导致页面切换白屏;
# 且新版 Chrome 会静默丢弃卸载阶段的同步 XHR,离开页那一刻的进度根本没存上。
# 现改为:卸载类保存优先 navigator.sendBeacon(浏览器专为此设计:不阻塞、
# 导航不取消、自动携带 cookie),依次回退 fetch(keepalive)→异步 XHR,
# 任何路径都不阻塞主线程;pause 监听改为显式匿名函数,
# 避免浏览器把 event 对象传进 sv 当作参数(旧代码因此每次暂停都走同步 XHR)。
# 替换令牌 __FID__/__AUTO__/__NEXT__/__TICK__/__GAP__/__RESUME__ 与原先一致,
# music_play 中的 .replace(...) 调用无需改动。
_PLAY_JS = ("<script>(function(){"
            "var a=document.getElementById('au');if(!a)return;"
            "var lastT=-1,lastSend=0,fid='__FID__',auto=__AUTO__,nxt=__NEXT__,seeked=false;"
            "function sv(unload){"
            "var t=Math.round(a.currentTime||0);if(t===lastT)return;lastT=t;"
            "var fd='fid='+fid+'&p='+t;"
            "try{if(navigator.sendBeacon){"
            "navigator.sendBeacon('/music/hold',"
            "new Blob([fd],{type:'application/x-www-form-urlencoded'}));return;}"
            "}catch(e){}"
            "try{fetch('/music/hold',{method:'POST',body:fd,keepalive:true,"
            "headers:{'Content-Type':'application/x-www-form-urlencoded'}})"
            ".catch(function(){});return;}catch(e){}"
            "var x=new XMLHttpRequest();x.open('POST','/music/hold',true);"
            "x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');"
            "x.send(fd);}"
            "a.addEventListener('timeupdate',function(){var n=new Date().getTime();"
            "if(n-lastSend>=__TICK__000){lastSend=n;sv(false);}},false);"
            "a.addEventListener('pause',function(){sv(false);},false);"
            "a.addEventListener('ended',function(){sv(true);"
            "if(auto&&nxt)location.href=nxt;},false);"
            "document.addEventListener('visibilitychange',function(){"
            "if(document.hidden)sv(true);},false);"
            "window.addEventListener('pagehide',function(){sv(true);},false);"
            "var e=document.getElementById('aerr');"
            "a.addEventListener('error',function(){if(e)e.style.display='';},false);"
            "function doSeek(){if(seeked)return;seeked=true;"
            "try{a.currentTime=__RESUME__;}catch(err){}}"
            "a.addEventListener('play',function(){"
            "if(seeked||__RESUME__<=__GAP__)return;"
            "a.addEventListener('canplay',doSeek,false);"
            "a.addEventListener('playing',doSeek,false);},false);"
            "})();</script>")


@bp.route("/music/play/<fid>")
def music_play(fid):
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("music")
    row = M.dbq(MUSIC_DB, "SELECT fid,title,artist,name,seconds FROM files WHERE fid=?",
                (fid,))
    if not row:
        return M.msg_page("音频不存在。", "/music")
    _, title, artist, name, secs = row[0]
    disp = title or os.path.splitext(name or "")[0]
    if request.args.get("t") == "0":
        hold_save(u, fid, 0.0)
        return redirect("/music/play/" + fid, 302)
    if request.args.get("autoplay") in ("0", "1"):
        autoplay_set(u, request.args.get("autoplay") == "1")
        return redirect("/music/play/" + fid, 302)
    resume = hold_get(u, fid)
    resumed = resume > HOLD_GAP
    auto = autoplay_get(u)
    order = [r[0] for r in M.dbq(MUSIC_DB, "SELECT fid FROM files" + _SORT_SQL)]
    try:
        idx = order.index(fid)
    except ValueError:
        idx = -1
    prev = order[idx - 1] if idx > 0 else None
    nxt = order[idx + 1] if 0 <= idx < len(order) - 1 else None
    nav = ("<a class='btn2' href='/music/play/%s'>‹ 上一首</a>" % prev) if prev \
        else "<a class='btn2' style='opacity:.4'>‹ 上一首</a>"
    nav += "<a class='btn2' href='/music/play/%s?t=0'>从头播放</a>" % fid
    nav += ("<a class='btn2' href='/music/play/%s'>下一首 ›</a>" % nxt) if nxt \
        else "<a class='btn2' style='opacity:.4'>下一首 ›</a>"
    swbtn = ("<form method='get' action='/music/play/%s' style='display:inline'>"
             "<input type='hidden' name='autoplay' value='%s'>"
             "<button class='mini'>%s</button></form>"
             % (fid, "0" if auto else "1", "关闭连播" if auto else "开启连播"))
    bits = []
    if artist:
        bits.append(str(artist))
    if secs:
        bits.append(fmt_len(secs))
    meta = " · ".join(bits)
    resume_tip = ("<p class='tip' style='color:#b7791f'>上次播放到 %s · 轻触播放从该处继续</p>"
                  % fmt_len(resume)) if resumed else ""
    js = (_PLAY_JS.replace("__RESUME__", str(int(resume)))
          .replace("__FID__", esc(fid))
          .replace("__AUTO__", "1" if auto else "0")
          .replace("__NEXT__", ('"/music/play/%s"' % nxt) if nxt else '""')
          .replace("__TICK__", str(TICK_SEND))
          .replace("__GAP__", str(HOLD_GAP)))
    body = (M.back_btn("/music") + "<h3>Music</h3>"
            f"<div class='plname'>{esc(disp)}</div>"
            f"<div class='plartist'>{esc(meta) if meta else ''}</div>"
            f"<audio id='au' controls preload='none' src='/music/audio/{esc(fid)}'></audio>"
            "<p id='aerr' class='err' style='display:none'>音频加载失败</p>"
            + resume_tip + "<div class='navbtns'>" + nav + "</div>"
            f"<div class='swline'><span class='tip'>连播:{'<b>开</b>' if auto else '<b>关</b>'}"
            f"</span><span>{swbtn}</span></div>"
            + M.REOPEN_TIP + M.FOOTER + js)
    return _shell(disp, body)


@bp.route("/music/audio/<fid>")
def music_audio(fid):
    if not M.current_user():
        return M.login_page()
    row = M.dbq(MUSIC_DB, "SELECT ext, path FROM files WHERE fid=?", (fid,))
    if not row:
        return M.msg_page("音频不存在。", "/music")
    ext, p = row[0]
    if not p or not os.path.exists(p):
        return M.msg_page("文件未找到，请重新扫描。", "/music")
    try:
        return send_file(p, mimetype=MIME.get(ext, "application/octet-stream"),
                         conditional=True)
    except Exception:
        return M.msg_page("文件读取失败。", "/music")


@bp.route("/music/hold", methods=["POST"])
def music_hold():
    u = M.current_user()
    if not u:
        return "", 204
    fid = request.form.get("fid", "")
    try:
        p = float(request.form.get("p") or 0)
    except (TypeError, ValueError):
        p = 0.0
    if M.dbq(MUSIC_DB, "SELECT 1 FROM files WHERE fid=?", (fid,)):
        hold_save(u, fid, p)
    return "", 204


@bp.route("/admin/music", methods=["GET", "POST"])
def admin_music():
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
            sset("folders", json.dumps(folders, ensure_ascii=False))
            for fd in folders:
                if not fd.startswith("\\\\"):
                    try:
                        os.makedirs(fd, exist_ok=True)
                    except OSError:
                        pass
            threading.Thread(target=scanner.scan_now, daemon=True).start()
            msg = "已保存"
        elif act == "scan":
            threading.Thread(target=scanner.scan_now, daemon=True).start()
            msg = "已扫描"
        elif act == "clearhold":
            M.dbq(MUSIC_DB, "DELETE FROM progress")
            M.dbq(MUSIC_DB, "DELETE FROM prefs")
            msg = "已清空"
    except Exception as e:
        msg = "操作失败：%s" % e
    try:
        folders = "\n".join(json.loads(sget("folders") or "[]"))
    except Exception:
        folders = ""
    try:
        n = int(M.dbq(MUSIC_DB, "SELECT COUNT(*) FROM files")[0][0])
        tot = M.dbq(MUSIC_DB, "SELECT IFNULL(SUM(seconds),0) FROM files")[0][0] or 0
        nid3 = int(M.dbq(MUSIC_DB, "SELECT COUNT(*) FROM files WHERE title<>''")[0][0])
    except Exception:
        n, tot, nid3 = 0, 0, 0
    hours, mins = int(tot // 3600), int(tot % 3600 // 60)
    mg = "已启用" if scanner.HAVE_MUTAGEN else "未安装 mutagen"
    body = (M.back_btn("/admin") + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + f"<p>共 {n} 首 · {hours} 小时 {mins} 分 · 含标题 {nid3} 首"
              f"<br><span class='tip'>元数据:{mg}</span></p>"
            "<form method='post' action='/admin/music'>"
            "<input type='hidden' name='act' value='save'>"
            "<h4>音乐目录（每行一个）</h4>"
            f"<textarea name='folders' rows='4'>{esc(folders)}</textarea>"
            "<button type='submit'>保存并扫描</button></form>"
            "<h4>操作</h4><p>"
            "<form method='post' action='/admin/music' style='display:inline'>"
            "<input type='hidden' name='act' value='scan'>"
            "<button class='mini'>扫描</button></form> "
            "<form method='post' action='/admin/music' style='display:inline'>"
            "<input type='hidden' name='act' value='clearhold'>"
            "<button class='mini'>清空进度与偏好</button></form></p>"
            "<p class='tip'><a href='/admin'>返回管理中心</a> · "
            "<a href='/music'>打开 Music</a></p>"
            + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}"
            f"<title>Music</title></head><body><h3>Music</h3>{body}</body></html>")


def start_background():
    scanner.start()
