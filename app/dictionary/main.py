# -*- coding: utf-8 -*-
import json
import os
from html import escape as esc
from urllib.parse import quote
from flask import Blueprint, redirect, request

from . import importer, mobi

M = None
log = None
DICT_DB = DICT_SRC = None

bp = Blueprint("dict", __name__)

PREF_LIMIT_MIN = 5
PREF_LIMIT_MAX = 20
PREF_LIMIT_DEFAULT = 12


def init(m, ast=None):
    global M, log, DICT_DB, DICT_SRC
    M = m
    DICT_DB = os.path.join(m.DATA_DIR, "dict.db")
    DICT_SRC = os.path.join(m.DATA_DIR, "dictsource")
    os.makedirs(DICT_SRC, exist_ok=True)
    log = m._mklog("relay.dict", os.path.join(m.DATA_DIR, "dict.log"))
    _init_db()
    importer.setup(M, log, DICT_DB, DICT_SRC)


def _init_db():
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS books(
        book_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE, entries INTEGER DEFAULT 0, imported_at TEXT DEFAULT '')""")
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS entries(
        book_id INTEGER NOT NULL, headword TEXT NOT NULL,
        headword_norm TEXT NOT NULL, content_html TEXT NOT NULL)""")
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS history(
        user TEXT NOT NULL, q TEXT NOT NULL, ts REAL NOT NULL)""")
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS prefs(
        user TEXT PRIMARY KEY, books TEXT DEFAULT '', limitn INTEGER DEFAULT 12)""")
    try:
        M.dbq(DICT_DB, "CREATE INDEX IF NOT EXISTS idx_norm ON entries(headword_norm)")
    except Exception:
        pass


# ---- 用户偏好:词典选择 + 返回条数 ----
def _book_list():
    return M.dbq(DICT_DB, "SELECT book_id, name FROM books ORDER BY book_id")


def prefs_get(u):
    """返回 (选中的 book_id 列表或 None=全部, 条数)。
    已删除的词典自动从选择中剔除;若选择被删空则回退为全部。"""
    sel, lim = None, PREF_LIMIT_DEFAULT
    try:
        r = M.dbq(DICT_DB, "SELECT books, limitn FROM prefs WHERE user=?", (u,))
        if r:
            try:
                ids = json.loads(r[0][0]) if r[0][0] else None
            except Exception:
                ids = None
            try:
                lim = int(r[0][1])
            except (TypeError, ValueError):
                lim = PREF_LIMIT_DEFAULT
            if ids:
                exist = {b[0] for b in _book_list()}
                ids = [i for i in ids if i in exist]
                sel = ids if ids else None
    except Exception:
        pass
    lim = max(PREF_LIMIT_MIN, min(PREF_LIMIT_MAX, lim))
    return sel, lim


def prefs_set(u, sel_ids, lim):
    lim = max(PREF_LIMIT_MIN, min(PREF_LIMIT_MAX, int(lim)))
    M.dbq(DICT_DB, "INSERT OR REPLACE INTO prefs(user,books,limitn) VALUES(?,?,?)",
          (u, json.dumps(sel_ids), lim))


DICT_STYLE = ("<style>"
              ".dentry{background:#f4f6f8;border-radius:6px;padding:10px;margin:8px 0}"
              ".dentry .md{margin-top:6px}"
              "details.dentry summary{cursor:pointer;font-size:15px;color:#2b6cb0}"
              ".dentry .md b{color:#1a4c8b}.dentry .md i{color:#4a5568}"
              ".hist a{display:inline-block;background:#e2e8f0;border-radius:6px;"
              "padding:6px 10px;margin:4px 6px 0 0;text-decoration:none;color:#2d3748;font-size:15px}"
              ".pick{background:#fff;border-radius:10px;padding:10px 12px;margin:6px 0;"
              "display:flex;align-items:center}"
              ".pick input{width:auto;margin:0}"
              ".pick span{margin-left:8px}"
              "</style>")


def _shell(title, body):
    u = M.current_user()
    js = M.hold_loc_js(u) if u else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}{M.ANIM_STYLE}"
            f"{DICT_STYLE}<title>{esc(title)}</title></head><body>{body}" + js + "</body></html>")


@bp.route("/dictionary")
def dict_home():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("dictionary")
    try:
        nb = M.dbq(DICT_DB, "SELECT COUNT(*) FROM books")[0][0]
        ne = M.dbq(DICT_DB, "SELECT IFNULL(SUM(entries),0) FROM books")[0][0]
    except Exception:
        nb, ne = 0, 0
    q = request.args.get("q", "").strip()
    sel, lim = prefs_get(u)
    body = (M.back_btn("/home") + "<h3>Dictionary</h3>"
            "<form method='get' action='/dictionary' style='display:flex;gap:6px'>"
            f"<input name='q' value='{esc(q)}' placeholder='输入单词或词语'>"
            "<button type='submit' style='width:auto;padding:10px 16px'>查询</button></form>"
            f"<p class='tip'>{nb} 部词典 · {ne:,} 词条</p>")
    selcnt = nb if sel is None else len(sel)
    body += ("<div class='rowline'><span class='tip'>已选 %d/%d 部 · 每次返回 %d 条</span>"
             "<span><a class='btn2' href='/dictionary/settings'>词典设置</a></span></div>"
             % (selcnt, nb, lim))
    if q:
        importer.hist_add(u, q)
        results = importer.search(q, cap=lim, book_ids=sel)
        if not results:
            body += "<p class='tip'>未找到“%s”</p>" % esc(q)
        else:
            parts = ["<p class='tip'>命中 %d 条</p>" % len(results)]
            for i, (hw, body_html, book) in enumerate(results):
                if i < 3:
                    parts.append("<div class='dentry'><div class='fname'>%s"
                                 "<span class='chip'>%s</span></div><div class='md'>%s</div></div>"
                                 % (esc(hw), esc(book), body_html))
                else:
                    summary = mobi.strip_tags(body_html)[:80]
                    parts.append("<details class='dentry'><summary><b>%s</b> "
                                 "<span class='chip'>%s</span> — %s…</summary>"
                                 "<div class='md'>%s</div></details>"
                                 % (esc(hw), esc(book), esc(summary), body_html))
            body += "".join(parts)
    hist = importer.hist_list(u)
    if hist:
        links = "".join("<a href='/dictionary?q=%s'>%s</a>" % (quote(h, safe=""), esc(h))
                        for h in hist)
        body += "<h4>最近查询</h4><div class='hist'>" + links + "</div>"
    return _shell("Dictionary", body + M.REOPEN_TIP + M.FOOTER)


@bp.route("/dictionary/settings", methods=["GET", "POST"])
def dict_settings():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("dictionary")
    books = _book_list()
    msg = ""
    if request.method == "POST":
        try:
            lim = int(request.form.get("limit", PREF_LIMIT_DEFAULT))
        except (TypeError, ValueError):
            lim = PREF_LIMIT_DEFAULT
        chosen, seen = [], set()
        for v in request.form.getlist("books"):
            try:
                iv = int(v)
            except ValueError:
                continue
            if iv not in seen:
                seen.add(iv)
                chosen.append(iv)
        exist = {b[0] for b in books}
        chosen = [i for i in chosen if i in exist]
        if not chosen:
            msg = "至少选择一部词典"
        else:
            prefs_set(u, chosen, lim)
            return redirect("/dictionary/settings?ok=1", 302)
    sel, lim = prefs_get(u)
    okc = "<p><span class='chip green'>已保存</span></p>" \
        if request.args.get("ok") == "1" else ""
    errc = "<p class='err'>%s</p>" % esc(msg) if msg else ""
    rows = ""
    for bid, nm in books:
        checked = "checked" if (sel is None or bid in sel) else ""
        rows += ("<label class='pick'><input type='checkbox' name='books' value='%d' %s>"
                 "<span>%s</span></label>" % (bid, checked, esc(nm)))
    body = (M.back_btn("/dictionary") + "<h3>词典设置</h3>" + okc + errc +
            "<form method='post' action='/dictionary/settings'>"
            "<h4>使用的词典</h4>"
            + (rows or "<p class='tip'>尚未导入词典</p>") +
            "<h4>每次返回条数（5-20）</h4>"
            "<input name='limit' type='number' min='%d' max='%d' value='%d'>"
            "<button>保存</button></form>"
            % (PREF_LIMIT_MIN, PREF_LIMIT_MAX, lim))
    return _shell("词典设置", body + M.REOPEN_TIP + M.FOOTER)


@bp.route("/admin/dictionary", methods=["GET", "POST"])
def admin_dict():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    act = request.form.get("act")
    try:
        if act == "scan":
            todo = importer.scan_files(force=False)
            if not todo:
                msg = "没有待导入的词典"
            elif importer.state()["state"] == "running":
                msg = "导入进行中"
            else:
                importer.import_async(todo)
                msg = "已开始导入 %d 个" % len(todo)
        elif act == "reimport":
            todo = importer.scan_files(force=True)
            if not todo:
                msg = "没有词典文件"
            elif importer.state()["state"] == "running":
                msg = "导入进行中"
            else:
                importer.import_async(todo)
                msg = "已重新导入 %d 个" % len(todo)
        elif act == "delbook":
            bid = request.form.get("id", "")
            M.dbq(DICT_DB, "DELETE FROM entries WHERE book_id=?", (bid,))
            M.dbq(DICT_DB, "DELETE FROM books WHERE book_id=?", (bid,))
            msg = "已删除"
        elif act == "clearhist":
            M.dbq(DICT_DB, "DELETE FROM history")
            msg = "历史已清空"
    except Exception as e:
        msg = "操作失败：%s" % e
    st = importer.state()
    st_line = "导入:%s" % st["state"]
    if st["state"] == "running":
        st_line += "(%s)" % st["book"]
    elif st["state"] == "done":
        st_line += "(%s:%d)" % (st["book"], st["count"])
    elif st["state"] == "error":
        st_line += "(%s:%s)" % (st["book"], st["err"])
    books = M.dbq(DICT_DB, "SELECT book_id, name, entries, imported_at FROM books ORDER BY book_id")
    brows = ""
    for bid, nm, cnt, at in books:
        brows += ("<tr><td>%s</td><td style='text-align:right'>%s</td><td>%s</td><td>"
                  "<form method='post' action='/admin/dictionary' style='display:inline'>"
                  "<input type='hidden' name='act' value='delbook'>"
                  "<input type='hidden' name='id' value='%s'>"
                  "<button class='mini'>删除</button></form></td></tr>"
                  % (esc(nm), f"{int(cnt or 0):,}", esc(at or ""), bid))
    try:
        names = sorted(os.listdir(DICT_SRC))
    except OSError:
        names = []
    existing = {b[1] for b in books}
    frows = ""
    for fn in names:
        if os.path.splitext(fn)[1].lower() not in mobi.SRC_EXTS:
            continue
        tag = "已导入" if os.path.splitext(fn)[0] in existing else "待导入"
        frows += "<tr><td>%s</td><td><span class='chip'>%s</span></td></tr>" % (esc(fn), tag)
    extra = "<meta http-equiv='refresh' content='5'>" if st["state"] == "running" else ""
    body = (M.back_btn("/admin")
            + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + "<p>" + esc(st_line) + "</p>"
              "<h4>操作</h4><p>"
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='scan'>"
              "<button class='mini'>扫描并导入</button></form> "
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='reimport'>"
              "<button class='mini'>重新导入全部</button></form> "
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='clearhist'>"
              "<button class='mini'>清空历史</button></form></p>"
              "<p class='tip'>将 .mobi/.prc 放入 data/dictionary/dictsource/；"
              "AZW3/HUFF 需 pip install mobi</p>"
              "<h4>已装词典</h4><table border='1'><tr><th>名称</th><th>词条</th><th>时间</th><th></th></tr>"
            + (brows or "<tr><td colspan='4' class='tip'>暂无</td></tr>")
            + "</table><h4>源文件</h4><table border='1'>"
            + (frows or "<tr><td class='tip'>空</td></tr>") + "</table>"
              "<p class='tip'><a href='/admin'>返回管理中心</a> · "
              "<a href='/dictionary'>打开 Dictionary</a></p>" + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{extra}{M.STYLE}"
            f"<title>Dictionary</title></head><body><h3>Dictionary</h3>{body}</body></html>")
