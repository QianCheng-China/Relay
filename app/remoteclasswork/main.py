# -*- coding: utf-8 -*-
import os
import threading
import time
from datetime import datetime
from html import escape as esc
from urllib.parse import quote
from flask import Blueprint, redirect, request

from . import kv, sync

M = None
log = None
RC_DB = None
bp = Blueprint("remoteclasswork", __name__)
FORCE_REFRESH_MIN = 10
SAVE_GAP = 5
_last_force = [0.0]
_save_ts = {}
_save_lock = threading.Lock()


def init(m, ast=None):
    global M, log, RC_DB
    M = m
    RC_DB = os.path.join(m.DATA_DIR, "rc.db")
    log = m._mklog("relay.rc", os.path.join(m.DATA_DIR, "rc.log"))
    _init_db()
    _sdefault("base_url", kv.DEF_BASE)
    _sdefault("namespace", "")
    _sdefault("password", "")
    _sdefault("app_id", "")
    _sdefault("rc_token", "")
    _sdefault("refresh_token", "")
    kv.setup(M, log, RC_DB, sget, sset,
             {"register_subjects": _register_subjects})
    sync.setup(M, log, RC_DB, kv)


def _init_db():
    M.dbq(RC_DB, "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    M.dbq(RC_DB, "CREATE TABLE IF NOT EXISTS subjects(name TEXT PRIMARY KEY)")
    M.dbq(RC_DB, """CREATE TABLE IF NOT EXISTS holds(
        user TEXT PRIMARY KEY, scroll_y INTEGER DEFAULT 0,
        edit_subject TEXT DEFAULT '')""")
    M.dbq(RC_DB, """CREATE TABLE IF NOT EXISTS drafts(
        user TEXT PRIMARY KEY, subject TEXT DEFAULT '',
        content TEXT DEFAULT '', ts REAL DEFAULT 0)""")
    M.dbq(RC_DB, """CREATE TABLE IF NOT EXISTS pending_ops(
        subject TEXT PRIMARY KEY, content TEXT NOT NULL, ts REAL NOT NULL,
        tries INTEGER DEFAULT 0, last_err TEXT DEFAULT '')""")


def sget(k, d=""):
    r = M.dbq(RC_DB, "SELECT value FROM settings WHERE key=?", (k,))
    return r[0][0] if r else d


def sset(k, v):
    M.dbq(RC_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))


def _sdefault(k, v):
    if not M.dbq(RC_DB, "SELECT value FROM settings WHERE key=?", (k,)):
        sset(k, v)


def _register_subjects(names):
    for n in names or []:
        n = (n or "").strip()
        if n:
            try:
                M.dbq(RC_DB, "INSERT OR IGNORE INTO subjects(name) VALUES(?)", (n,))
            except Exception:
                pass


def list_subjects(cache_data):
    rows = [r[0] for r in M.dbq(RC_DB, "SELECT name FROM subjects ORDER BY rowid")]
    if cache_data:
        for n in (cache_data.get("homework") or {}).keys():
            if n and n not in rows:
                rows.append(n)
    return rows


def perm_list(subject):
    raw = sget("perm_" + subject, "")
    return [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]


def has_perm(u, subject):
    lst = perm_list(subject)
    return ("*" in lst) or (u in lst)


# ---- Hold ----
def hold_get(u):
    r = M.dbq(RC_DB, "SELECT scroll_y, edit_subject FROM holds WHERE user=?", (u,))
    if r:
        return {"scroll": int(r[0][0] or 0), "edit": r[0][1] or ""}
    return {"scroll": 0, "edit": ""}


def hold_set(u, edit=None):
    cur = hold_get(u)
    if edit is not None:
        cur["edit"] = edit
    M.dbq(RC_DB, "INSERT OR REPLACE INTO holds VALUES(?,?,?)",
          (u, cur["scroll"], cur["edit"]))


def draft_save(u, subject, content):
    try:
        M.dbq(RC_DB, "INSERT OR REPLACE INTO drafts VALUES(?,?,?,?)",
              (u, subject, content[:20000], time.time()))
    except Exception as e:
        log.warning("草稿保存失败 %s", e)


def draft_load(u):
    try:
        r = M.dbq(RC_DB, "SELECT subject, content FROM drafts WHERE user=?", (u,))
        if r:
            return {"subject": r[0][0] or "", "content": r[0][1] or ""}
    except Exception:
        pass
    return {"subject": "", "content": ""}


def draft_clear(u):
    try:
        M.dbq(RC_DB, "DELETE FROM drafts WHERE user=?", (u,))
    except Exception:
        pass


# ---- 页面 ----
RC_STYLE = ("<style>"
            ".rcbar{display:flex;justify-content:space-between;align-items:center;"
            "margin:2px 0 8px}"
            ".rrefresh{color:#2b6cb0;text-decoration:none;font-size:15px}"
            ".subcard{display:block;padding:12px 14px;border-radius:10px;margin:8px 0;"
            "background:#eef0f3;text-decoration:none;color:inherit}"
            ".subcard.perm{background:#dbeafe}"
            ".subcard .fname{font-size:18px;font-weight:bold;color:#1a202c}"
            ".subcard .fmeta{font-size:13px;color:#718096;margin-top:4px;"
            "word-break:break-all}"
            ".editor textarea{min-height:340px;line-height:1.5}"
            ".rcrow{display:flex;gap:8px;margin:8px 0}"
            ".rcrow .btn2{flex:1;text-align:center;margin:0}"
            ".ro{background:#f4f6f8;border-radius:6px;padding:10px;white-space:pre-wrap;"
            "word-wrap:break-word;max-height:60vh;overflow-y:auto}</style>")

# 草稿自动保存;__rcSkipSave() 供「从远端覆盖」调用:
# 跳过 pagehide/hidden 的草稿保存,避免旧内容在清除后又被写回
_EDIT_JS = ("<script>(function(){"
            "var ta=document.getElementById('content');if(!ta)return;"
            "var t=null,subm=false;"
            "function sv(sync){var x=new XMLHttpRequest();"
            "x.open('POST','/remoteclasswork/draft',!!sync);"
            "x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');"
            "x.send('subject=__SUBJ__&content='+encodeURIComponent(ta.value));}"
            "ta.addEventListener('input',function(){if(t)clearTimeout(t);"
            "t=setTimeout(function(){if(!subm)sv();},800);});"
            "var f=document.getElementById('svform');"
            "if(f)f.addEventListener('submit',function(){subm=true;});"
            "window.__rcSkipSave=function(){subm=true;};"
            "document.addEventListener('visibilitychange',function(){"
            "if(document.hidden&&!subm)sv(true);});"
            "window.addEventListener('pagehide',function(){if(!subm)sv(true);});"
            "})();</script>")


def _shell(title, body):
    u = M.current_user()
    js = M.hold_loc_js(u) if u else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}{M.ANIM_STYLE}"
            f"{RC_STYLE}<title>{esc(title)}</title></head><body>{body}"
            + js + "</body></html>")


@bp.route("/remoteclasswork")
def rc_home():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("remoteclasswork")
    if request.args.get("refresh") == "1":
        if time.time() - _last_force[0] >= FORCE_REFRESH_MIN:
            _last_force[0] = time.time()
            kv.fetch_today(force=True)
    kv.ensure_fresh()
    cache = kv.snapshot()
    err = cache.get("err") or ""
    data = cache.get("data") or {}
    hw = data.get("homework") or {}
    h = hold_get(u)
    if "edit" in request.args:
        open_subj = request.args.get("edit", "").strip()
        if open_subj and has_perm(u, open_subj):
            hold_set(u, edit=open_subj)
        elif not open_subj:
            hold_set(u, edit="")
    else:
        open_subj = h["edit"] if (h["edit"] and has_perm(u, h["edit"])) else ""
    can_edit_open = bool(open_subj) and has_perm(u, open_subj)
    if request.args.get("fresh") == "1" and can_edit_open:
        draft_clear(u)                 # 「从远端覆盖」:清草稿,以云端内容渲染
    banner = ""
    serr = request.args.get("serr", "")
    if serr:
        banner += "<p class='err'>" + esc(serr) + "</p>"
    if request.args.get("saved") == "offline":
        banner += "<p class='queue'>远端暂不可达，已暂存，恢复后自动同步</p>"
    pn = sync.count()
    if pn:
        banner += "<p class='tip' style='color:#b7791f'>队列存在 %d 条修改待同步</p>" % pn
    # 令牌提示:仅保留"即将过期"预警;过期横幅已按要求移除
    rem = kv.token_remaining()
    if kv.mode() == "token" and rem is not None and 0 < rem < 86400:
        banner += ("<p class='tip' style='color:#b7791f'>令牌将在 %.1f 小时后过期</p>"
                   % (rem / 3600))
    if err:
        banner += "<p class='tip'>同步异常（%s），显示缓存</p>" % esc(err[:80])
    date_line = "今日作业 · " + datetime.strptime(kv._today(), "%Y%m%d").strftime("%Y-%m-%d")
    if cache.get("ts"):
        date_line += " · 更新于 %d 秒前" % int(time.time() - cache["ts"])
    items = ""
    for name in list_subjects(data):
        qname = quote(name, safe="")
        entry = hw.get(name) or {}
        content = str(entry.get("content") or "")
        if open_subj == name and can_edit_open:
            draft = draft_load(u)
            ta_val = content
            if draft["subject"] == name and draft["content"]:
                ta_val = draft["content"]   # 静默恢复草稿(不再显示提示文字)
            items += (f"<div class='subcard perm' style='padding:8px 12px'>"
                      f"<div class='fname'>{esc(name)} · 编辑中</div></div>"
                      "<div class='editor'>"
                      "<form method='post' action='/remoteclasswork/save' id='svform'>"
                      f"<input type='hidden' name='subject' value='{esc(name)}'>"
                      f"<textarea name='content' id='content'>{esc(ta_val)}</textarea>"
                      "<button type='submit'>保存</button></form>"
                      "<div class='rcrow'>"
                      f"<a class='btn2' href='/remoteclasswork?edit='>收起</a>"
                      f"<a class='btn2' href='/remoteclasswork?edit={qname}&amp;fresh=1' "
                      "onclick=\"__rcSkipSave();\">"
                      "从远端覆盖</a></div></div>"
                      + _EDIT_JS.replace("__SUBJ__", qname))
        elif open_subj == name:
            items += (f"<div class='subcard' style='padding:8px 12px'>"
                      f"<div class='fname'>{esc(name)} · 只读</div></div>"
                      f"<div class='ro'>{esc(content or '（暂无内容）')}</div>"
                      "<a class='btn2' href='/remoteclasswork'>收起</a>")
        else:
            meta = (content[:60] + "…") if len(content) > 60 else (content or "（暂无内容）")
            cls = "subcard perm" if has_perm(u, name) else "subcard"
            items += (f"<a class='{cls}' href='/remoteclasswork?edit={qname}'>"
                      f"<div class='fname'>{esc(name)}</div>"
                      f"<div class='fmeta'>{esc(meta)}</div></a>")
    if not items:
        items = "<p class='tip'>暂无作业数据</p>"
    body = (f"<div class='rcbar'>{M.back_btn('/home')}"
            f"<a class='btn2' href='/remoteclasswork?refresh=1'>⟳ 刷新</a></div>"
            f"<h3>RemoteClasswork</h3>"
            f"{banner}<p class='tip'>{esc(date_line)} · 浅蓝=可编辑 · 浅灰=只读</p>"
            + items + M.REOPEN_TIP + M.FOOTER)
    return _shell("RemoteClasswork", body)


@bp.route("/remoteclasswork/save", methods=["POST"])
def rc_save():
    u = M.current_user()
    if not u:
        return M.login_page()
    subject = request.form.get("subject", "").strip()
    content = request.form.get("content", "")
    if not subject or not has_perm(u, subject):
        return M.msg_page("无该学科编辑权限", "/remoteclasswork")
    now = time.time()
    blocked, wait = False, 0
    with _save_lock:
        last = _save_ts.get((u, subject), 0.0)
        if now - last < SAVE_GAP:
            blocked, wait = True, int(SAVE_GAP - (now - last)) + 1
        else:
            _save_ts[(u, subject)] = now
    if blocked:
        return redirect("/remoteclasswork?edit=" + quote(subject, safe="") +
                        "&serr=" + quote("保存过于频繁，请 %d 秒后再试" % wait))
    ok, serr = kv.save_subject(subject, content)
    if ok:
        draft_clear(u)
        hold_set(u, edit="")
        return redirect("/remoteclasswork")
    sync.queue_op(subject, content)
    draft_clear(u)
    hold_set(u, edit="")
    return redirect("/remoteclasswork?saved=offline")


@bp.route("/remoteclasswork/draft", methods=["POST"])
def rc_draft():
    u = M.current_user()
    if not u:
        return "", 204
    subj = request.form.get("subject", "").strip()
    if not subj:
        return "", 204
    draft_save(u, subj, request.form.get("content", ""))
    return "", 204


# ---- 管理 ----
@bp.route("/admin/remoteclasswork", methods=["GET", "POST"])
def admin_rc():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    act = request.form.get("act")
    test_out = None
    try:
        if act == "save":
            sset("base_url", request.form.get("base_url", "").strip() or kv.DEF_BASE)
            sset("namespace", request.form.get("namespace", "").strip())
            sset("password", request.form.get("password", "").strip())
            sset("app_id", request.form.get("app_id", "").strip())
            sset("rc_token", request.form.get("rc_token", "").strip())
            sset("refresh_token", request.form.get("refresh_token", "").strip())
            for ln in request.form.get("newsubj", "").replace("，", ",") \
                    .replace("、", ",").split(","):
                n = ln.strip()
                if n:
                    _register_subjects([n])
            for (n,) in M.dbq(RC_DB, "SELECT name FROM subjects"):
                v = request.form.get("perm_" + n)
                if v is not None:
                    sset("perm_" + n, v.strip())
            msg = "已保存"
        elif act == "test":
            test_out = kv.test_connection()
        elif act == "delsubj":
            n = request.form.get("name", "").strip()
            M.dbq(RC_DB, "DELETE FROM subjects WHERE name=?", (n,))
            msg = "已移除"
        elif act == "clearhold":
            M.dbq(RC_DB, "DELETE FROM drafts")
            M.dbq(RC_DB, "DELETE FROM holds")
            msg = "已清空"
        elif act == "clearcache":
            with kv._cache_lock:
                kv.CACHE.update({"ts": 0.0, "date": "", "data": None, "err": ""})
            try:
                os.remove(kv.CACHE_PATH)
            except OSError:
                pass
            msg = "缓存已清除"
        elif act == "syncnow":
            sync.once()
            msg = "剩余 %d 条" % sync.count()
        elif act == "clearqueue":
            M.dbq(RC_DB, "DELETE FROM pending_ops")
            msg = "队列已清空"
    except Exception as e:
        msg = "操作失败：%s" % e
    cache = kv.snapshot()
    cache_err, cache_ts = cache.get("err") or "", cache.get("ts") or 0.0
    pn = sync.count()
    st_rows = ""
    for (n,) in M.dbq(RC_DB, "SELECT name FROM subjects ORDER BY rowid"):
        st_rows += ("<tr><td>%s</td><td><input name='perm_%s' value='%s'></td></tr>"
                    % (esc(n), esc(n), esc(sget("perm_" + n))))
    del_rows = ""
    for (n,) in M.dbq(RC_DB, "SELECT name FROM subjects ORDER BY rowid"):
        del_rows += ("<tr><td>%s</td><td><form method='post' "
                     "action='/admin/remoteclasswork'>"
                     "<input type='hidden' name='act' value='delsubj'>"
                     "<input type='hidden' name='name' value='%s'>"
                     "<button class='mini'>移除</button></form></td></tr>"
                     % (esc(n), esc(n)))
    mode_line = "令牌" if kv.mode() == "token" else "鉴权"
    cache_age = "从未获取" if not cache_ts else "%d 秒前" % int(time.time() - cache_ts)
    tok_rem = ""
    rem = kv.token_remaining()
    if rem is not None:
        tok_rem = "已过期" if rem <= 0 else "剩余 %.1f 天" % (rem / 86400)
    test_html = ("<h4>连接测试</h4><pre>" + esc("\n".join(test_out)) + "</pre>") \
        if test_out is not None else ""
    body = (M.back_btn("/admin") + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + f"<p>模式：<b>{mode_line}</b> · 令牌:{tok_rem or '—'} · 缓存:{cache_age} · "
              f"离线队列:<b>{pn}</b>"
              f"{(' · 异常:' + esc(cache_err)[:80]) if cache_err else ''}</p>"
            + "<h4>离线队列</h4><p>"
              "<form method='post' action='/admin/remoteclasswork' style='display:inline'>"
              "<input type='hidden' name='act' value='syncnow'>"
              "<button class='mini'>立即同步</button></form> "
              "<form method='post' action='/admin/remoteclasswork' style='display:inline'>"
              "<input type='hidden' name='act' value='clearqueue'>"
              "<button class='mini'>清空队列</button></form></p>"
            + "<form method='post' action='/admin/remoteclasswork'>"
              "<input type='hidden' name='act' value='save'>"
              "<h4>KV 连接</h4>"
              "<p class='tip'>直接令牌非空用令牌模式，留空用鉴权模式</p>"
              f"<label>Base URL<input name='base_url' value='{esc(sget('base_url'))}'></label>"
              f"<label>namespace<input name='namespace' value='{esc(sget('namespace'))}'></label>"
              f"<label>password<input name='password' value='{esc(sget('password'))}'></label>"
              f"<label>appId<input name='app_id' value='{esc(sget('app_id'))}'></label>"
              f"<label>直接令牌 token<textarea name='rc_token' rows='3'>"
              f"{esc(sget('rc_token'))}</textarea></label>"
              f"<label>refresh_token（选填）"
              f"<textarea name='refresh_token' rows='2'>"
              f"{esc(sget('refresh_token'))}</textarea></label>"
              "<h4>学科权限（逗号分隔用户名，* =全部）</h4>"
              "<table border='1'><tr><th>学科</th><th>可编辑用户</th></tr>"
            + (st_rows or "<tr><td colspan='2' class='tip'>暂无学科</td></tr>")
            + "</table><h4>新增学科（逗号分隔）</h4>"
              "<input name='newsubj' placeholder='如：美术，信息技术'>"
              "<button type='submit'>保存全部设置</button></form>"
            + test_html
            + "<h4>测试连接</h4><form method='post' action='/admin/remoteclasswork'>"
              "<input type='hidden' name='act' value='test'>"
              "<button type='submit'>立即测试</button></form>"
              "<h4>移除学科</h4><table border='1'>"
            + (del_rows or "<tr><td class='tip'>暂无</td></tr>")
            + "</table>"
              "<h4>维护</h4><p>"
              "<form method='post' action='/admin/remoteclasswork' style='display:inline'>"
              "<input type='hidden' name='act' value='clearhold'>"
              "<button class='mini'>清空 Hold</button></form> "
              "<form method='post' action='/admin/remoteclasswork' style='display:inline'>"
              "<input type='hidden' name='act' value='clearcache'>"
              "<button class='mini'>清除缓存</button></form></p>"
            + "<p class='tip'><a href='/admin'>返回管理中心</a> · "
              "<a href='/remoteclasswork'>打开</a></p>"
            + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}"
            f"<title>RemoteClasswork</title></head><body><h3>RemoteClasswork</h3>"
            f"{body}</body></html>")
