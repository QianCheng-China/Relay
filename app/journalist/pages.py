# -*- coding: utf-8 -*-
"""读者页面:/journalist(今日要闻/继续阅读/主题/搜索)、/journalist/read(背景框/分页/中英对照)、
img/dict/trans 路由。文章入库即可见;摘要/主题在 AI 处理后补上。
滚动位置由 ui.shell 自带的 hold_loc_js 按 URL 记;本 App 记"上次文章/页码"。"""
import json
import re
import time
from datetime import datetime
from html import escape as esc
from urllib.parse import urlencode

from flask import jsonify, redirect, request, send_from_directory

from . import aiworker, core, textproc
from .core import bp

CSS = ("<style>.jcard{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:10px;margin:8px 0}"
       ".jcard.pin{border-color:#f59e0b}.jsum{color:#374151;font-size:14px;margin:4px 0}"
       "details.jbg{background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:8px 12px;margin:8px 0}"
       "details.jbg summary{font-weight:600;font-size:17px}details.jbg ol{padding-left:20px;margin:6px 0}"
       "#jbody{line-height:1.8;word-break:break-word}#jbody img{max-width:100%;height:auto;display:block;margin:8px auto}"
       ".jtr{color:#1d4ed8;background:#eff6ff;border-left:3px solid #93c5fd;padding:4px 8px;margin:-6px 0 10px;font-size:15px}"
       "#jdict{display:none;position:fixed;right:12px;bottom:12px;width:300px;max-height:40vh;overflow:auto;"
       "background:#fff;border:1px solid #d1d5db;border-radius:10px;padding:8px;box-shadow:0 4px 12px #0002;z-index:9}"
       ".jent{border-top:1px solid #eee;padding:4px 0}.jmiss{color:#9ca3af}"
       ".jnav{display:flex;justify-content:space-between;align-items:center;margin:12px 0}</style>")
JS = """<script>
(function(){
 var box=document.getElementById('jdict'),body=document.getElementById('jbody');
 if(!box||!body)return;
 function esc(s){return String(s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
 body.addEventListener('mouseup',function(){
  setTimeout(function(){
   var sel=window.getSelection();var w=(sel?sel.toString():'').trim();
   if(!w||w.indexOf(' ')>=0||w.length>40)return;
   box.style.display='block';box.innerHTML='<b>'+esc(w)+'</b> 查询中…';
   var x=new XMLHttpRequest();x.open('POST','/journalist/dict',true);
   x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');
   x.onreadystatechange=function(){if(x.readyState!==4)return;
     var j=[];try{j=JSON.parse(x.responseText);}catch(e){}
     box.innerHTML=j.length?j.map(function(e){return '<div class="jent"><b>'+esc(e[0])+'</b> <span class="tip">'+esc(e[2])
       +'</span><div>'+e[1]+'</div></div>';}).join(''):'<b>'+esc(w)+'</b>:词典未收录';
     box.scrollIntoView({block:'nearest'});};
   x.send('w='+encodeURIComponent(w));
  },10);
 });
})();
</script>"""
COLS = ("a.id,a.src,s.name,a.title,a.title_zh,a.lang,a.summary,a.tags,a.topics,a.published,"
        "a.npages,a.pinned,a.fetched,a.ai_state")


def _topics():
    return {r[0]: r for r in core.q("SELECT id,name,kw,enabled,color FROM j_topics")}


def _list(topic=None, kw=None, limit=40, offset=0):
    """全部文章:入库即可见(不要求 AI 完成);摘要/主题在 AI 处理后补上。"""
    where, args = [], []
    if topic:                                     # 主题标签在 AI 处理后才有
        where.append("(',' || a.topics || ',') LIKE '%,' || ? || ',%'")   # ? 必须在字符串外拼接
        args.append(int(topic))
    if kw:
        where.append("(a.title LIKE ? OR a.title_zh LIKE ? OR a.tags LIKE ?)")
        args += ["%" + kw + "%"] * 3
    return core.q("SELECT " + COLS + " FROM j_articles a JOIN j_sources s ON s.id=a.src WHERE "
                  + (" AND ".join(where) or "1=1")
                  + " ORDER BY a.pinned DESC, a.fetched DESC LIMIT ? OFFSET ?", tuple(args + [limit, offset]))


def _today():
    """今天抓到的文章:入库即显示,AI 完成的排前(不因 Key 未配置而空白)。"""
    d0 = time.strftime("%Y-%m-%d")
    day0 = time.mktime(time.strptime(d0, "%Y-%m-%d"))
    return core.q("SELECT " + COLS + " FROM j_articles a JOIN j_sources s ON s.id=a.src "
                  "WHERE a.fetched>=? OR substr(a.published,1,10)=? "
                  "ORDER BY a.pinned DESC, (a.ai_state='ok') DESC, a.fetched DESC LIMIT 10", (day0, d0))


def _card(r, tp):
    (aid, _sid, sname, title, tzh, lang, summ, tags, topics, pub, np, pin, ft, ai) = r
    if lang == "en" and tzh and tzh != title:
        head = "%s<br><span class='tip'>%s</span>" % (esc(tzh), esc(title))
    else:
        head = esc(tzh or title)
    chips = "".join("<a class='chip' href='/journalist?t=%d'>%s</a>" % (i, esc(tp[i][1]))
                    for i in json.loads(topics or "[]") if i in tp)
    tg = "".join("<span class='chip'>%s</span>" % esc(t) for t in json.loads(tags or "[]")[:3])
    when = pub[:16] if pub else datetime.fromtimestamp(ft or time.time()).strftime("%m-%d %H:%M")
    return ("<div class='jcard%s'><a href='/journalist/read?aid=%d'><b>%s</b></a>"
            "<div class='tip'>%s · %s · %d 页%s%s%s</div>%s<div>%s%s</div></div>"
            % (" pin" if pin else "", aid, head, esc(sname), esc(when), np,
               " ★置顶" if pin else "", " 英文" if lang == "en" else "",
               " <span class='chip'>AI 处理中</span>" if ai == "todo" else
               (" <span class='chip'>AI 未处理</span>" if ai != "ok" else ""),
               ("<div class='jsum'>%s</div>" % esc(summ[:120])) if summ else "", chips, tg))


@bp.route("/journalist")
def home():
    u = core.current_user()
    if not u:
        return core.login_page()
    core.hold()
    try:
        tid = int(request.args.get("t") or 0)
    except ValueError:
        tid = 0
    try:
        off = max(0, int(request.args.get("o") or 0))
    except ValueError:
        off = 0
    kw = request.args.get("q", "").strip()[:40]
    tp = _topics()
    base = {}
    if tid:
        base["t"] = tid
    if kw:
        base["q"] = kw

    def url(o):
        d = dict(base)
        if o:
            d["o"] = o
        return "/journalist" + (("?" + urlencode(d)) if d else "")

    bar = "<div class='tabs'><a href='%s' class='%s'>全部</a>%s</div>" % (
        url(0), "on" if not tid else "",
        "".join("<a href='/journalist?t=%d' class='%s'>%s</a>" % (i, "on" if i == tid else "", esc(r[1]))
                for i, r in sorted(tp.items()) if r[3]))
    prog = core.q("SELECT p.aid,p.page,a.title,a.title_zh,a.npages,s.name FROM j_progress p "
                  "JOIN j_articles a ON a.id=p.aid JOIN j_sources s ON s.id=a.src WHERE p.uname=? "
                  "ORDER BY p.ts DESC LIMIT 5", (u,))
    cont = "".join("<p><a href='/journalist/read?aid=%d&p=%d'>%s</a> <span class='tip'>%s · 第 %d/%d 页</span></p>"
                   % (r[0], r[1], esc(r[3] or r[2]), esc(r[5]), r[1], r[4]) for r in prog)
    rows = _list(tid, kw, 40, off)
    st = core.q("SELECT count(*),sum(ai_state='todo') FROM j_articles")[0]
    note = ("<p class='tip'>%d 篇正在整理摘要与主题,稍后自动补上。</p>" % st[1]) if st[1] else ""
    body = ("<h3>今日要闻</h3>" + ("".join(_card(r, tp) for r in _today()) or "<p class='tip'>今天暂无</p>")
            + "<h3>继续阅读</h3>" + (cont or "<p class='tip'>无</p>")
            + "<h3>全部</h3>" + bar + note
            + "<form method='get' action='/journalist'><input name='q' value='%s' placeholder='搜索标题/标签'>"
              "<button class='mini'>搜索</button></form>" % esc(kw)
            + ("".join(_card(r, tp) for r in rows) or
               "<p class='tip'>暂无文章:请管理员在 /admin/journalist 添加来源(保存后自动抓取)</p>")
            + ("<p><a href='%s'>更多 ›</a></p>" % url(off + 40) if len(rows) >= 40 else ""))
    return core.page("Journalist", body, "/home", CSS)


@bp.route("/journalist/read")
def read():
    u = core.current_user()
    if not u:
        return core.login_page()
    try:
        aid = int(request.args.get("aid") or 0)
    except ValueError:
        aid = 0
    r = core.q("SELECT a.title,a.title_zh,a.lang,a.summary,a.points,a.tags,a.topics,a.published,a.pages,"
               "a.npages,s.name,a.url,a.ai_state,a.trans,a.trans_state,a.trans_err FROM j_articles a "
               "JOIN j_sources s ON s.id=a.src WHERE a.id=?", (aid,)) if aid else []
    if not r:
        return core.page("Journalist", "<p class='err'>文章不存在</p><p><a href='/journalist'>返回</a></p>", "", CSS)
    core.hold()
    (title, tzh, lang, summ, pts, tags, topics, pub, pages, np, sname, url, ai,
     trans, tstate, terr) = r[0]
    pages = json.loads(pages or "[]") or [""]
    try:
        pg = max(1, min(int(request.args.get("p") or 1), len(pages)))
    except ValueError:
        pg = 1
    core.q("INSERT OR REPLACE INTO j_progress VALUES(?,?,?,?)", (u, aid, pg, time.time()))
    tp = _topics()
    chips = "".join("<a class='chip' href='/journalist?t=%d'>%s</a>" % (i, esc(tp[i][1]))
                    for i in json.loads(topics or "[]") if i in tp)
    pts_li = "".join("<li>%s</li>" % esc(x) for x in json.loads(pts or "[]"))
    box = ("<details class='jbg' open><summary>%s</summary>"
           "<div class='tip'>%s · %s · %s%s</div>%s<div class='jsum'>%s</div><ol>%s</ol><div>%s%s</div>"
           "<div class='tip'><a href='%s' target='_blank'>查看原文</a></div></details>"
           % (esc(tzh or title), esc(sname), esc(pub[:16]), esc("中文" if lang == "zh" else "英文"),
              "" if ai == "ok" else " · AI 未处理",
              "" if (lang == "zh" or not tzh) else "<div class='tip'>%s</div>" % esc(title),
              esc(summ), pts_li, chips,
              "".join("<span class='chip'>%s</span>" % esc(t) for t in json.loads(tags or "[]")), esc(url)))
    # ---- 中英对照:分页按块切、<p> 不跨页 → 本页 <p> 的全局序号 = 前几页 <p> 数 ----
    trans = json.loads(trans) if trans else {}
    show = bool(trans) and request.args.get("tr") != "0"
    html = pages[pg - 1]
    if show:
        idx = [sum(len(textproc.P.findall(pages[i])) for i in range(pg - 1))]

        def repl(m):
            i = idx[0]
            idx[0] += 1
            zh = trans.get(str(i))
            return m.group(0) + ("<p class='jtr'>%s</p>" % esc(zh) if zh else "")
        html = textproc.P.sub(repl, html)
    acts = []
    if lang == "en":
        if trans:
            acts.append("<a href='/journalist/read?aid=%d&p=%d&tr=%d'>对照:%s</a>"
                        % (aid, pg, 0 if show else 1, "开" if show else "关"))
        elif tstate == "todo":
            acts.append("<span class='tip'>对照翻译排队中…</span>")
        else:
            acts.append("<form method='post' action='/journalist/trans' style='display:inline'>"
                        "<input type='hidden' name='aid' value='%d'>"
                        "<button class='mini'>生成中英对照</button></form>" % aid)
    if tstate == "err":
        acts.append("<span class='err'>翻译失败:%s</span>" % esc(terr or ""))
    tr_q = "" if show else "&tr=0"
    nav = ("<div class='jnav'>%s <span>第 %d/%d 页</span> %s</div>"
           % ("<a href='/journalist/read?aid=%d&p=%d%s'>‹ 上一页</a>" % (aid, pg - 1, tr_q)
              if pg > 1 else "<span></span>", pg, len(pages),
              "<a href='/journalist/read?aid=%d&p=%d%s'>下一页 ›</a>" % (aid, pg + 1, tr_q)
              if pg < len(pages) else "<a href='/journalist'>返回列表</a>"))
    return core.page(tzh or title,
                     box + "<div>%s</div><div id='jbody'>%s</div>%s<div id='jdict'></div>"
                     % (" ".join(acts), html, nav) + JS,
                     "/home", CSS)


@bp.route("/journalist/img/<fn>")
def img(fn):
    if not re.match(r"^[0-9a-f]{16}\.(jpg|gif)$", fn):
        return "bad", 404
    return send_from_directory(core.IMG_DIR, fn)


@bp.route("/journalist/dict", methods=["POST"])
def dict_lookup():
    u = core.current_user()
    if not u:
        return jsonify([])
    return jsonify(core.dict_search((request.form.get("w") or "").strip()[:60], u))


@bp.route("/journalist/trans", methods=["POST"])
def trans_req():
    u = core.current_user()
    if not u:
        return core.login_page()
    try:
        aid = int(request.form.get("aid") or 0)
    except ValueError:
        aid = 0
    ok, msg = aiworker.request_translation(aid)
    if not ok:
        return core.page("Journalist", "<p class='err'>%s</p><p><a href='/journalist/read?aid=%d'>返回</a></p>"
                         % (esc(msg), aid), "", CSS)
    return redirect("/journalist/read?aid=%d" % aid)
