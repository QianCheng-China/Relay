# -*- coding: utf-8 -*-
"""/admin/journalist:来源(RSS)、主题、参数、置顶、维护。仅管理员可达。"""
import json
import time
from html import escape as esc

from flask import request

from . import aiworker, core, sources, worker
from .core import bp

COUNT_IN_TOPIC = "SELECT count(*) FROM j_articles WHERE (','||topics||',') LIKE '%,' || ? || ',%'"


def _src_form(s=None):
    s = s or {}
    en = (s.get("lang") or "zh") == "en"
    return ("<form method='post'>"
            "<input type='hidden' name='act' value='src_save'><input type='hidden' name='id' value='%d'>"
            "名称 <input name='name' value='%s' placeholder='中国新闻网' style='width:110px'> "
            "地址 <input name='url' value='%s' placeholder='https://www.chinanews.com.cn/rss/china.xml' "
            "style='width:280px'> 语言 <select name='lang'><option value='zh'%s>中</option>"
            "<option value='en'%s>英</option></select> 间隔 <input name='interval' value='%s' style='width:40px'> 分 "
            "采纳 <input name='keep' value='%s' style='width:40px'> 篇 "
            "selector <input name='selector' value='%s' placeholder='可选' style='width:110px'> "
            "<input type='checkbox' name='enabled' value='1'%s> 启用 "
            "<button class='mini' type='submit'>保存</button> "
            "<button class='mini' name='test' value='1' type='submit'>测试</button>%s</form>"
            % (int(s.get("id") or 0), esc(s.get("name", "")), esc(s.get("url", "")),
               "" if not en else " selected", " selected" if en else "",
               int(s.get("interval") or 30), int(s.get("keep") or 10), esc(s.get("selector", "")),
               " checked" if s.get("enabled", 1) else "",
               " <a href='/admin/journalist'>返回</a>" if s.get("id") else ""))


def _status(enabled, name, last_err):
    if not enabled:
        return "停用"
    if core._state["fetch"] != "idle" and core._state.get("fetch_src") == name:
        return "抓取中"
    if last_err:
        return "<span class='err' title='%s'>错误</span>" % esc(last_err[:120])
    return "正常"


def _admin():
    if not core.admin_ok():
        return core.admin_login_page()
    msg = ""
    if request.method == "POST":
        act = request.form.get("act", "")
        f = request.form
        try:
            if act == "src_save" and f.get("test"):
                msg = sources.test_feed(f.get("url", ""), f.get("selector", ""), f.get("referer", ""))
            elif act == "src_save":
                url = f.get("url", "").strip()
                if not url.startswith("http"):
                    raise ValueError("地址无效")
                vals = (f.get("name", "来源")[:30], url[:300], f.get("lang", "zh"),
                        int(f.get("interval") or 30), int(f.get("keep") or 10),
                        f.get("selector", "")[:60], 1 if f.get("enabled") else 0)
                sid = int(f.get("id") or 0)
                if sid:
                    core.q("UPDATE j_sources SET name=?,url=?,lang=?,interval_min=?,keep=?,selector=?,enabled=? "
                           "WHERE id=?", vals + (sid,))
                    msg = "已保存"
                else:
                    core.q("INSERT INTO j_sources(name,url,lang,interval_min,keep,selector,enabled) "
                           "VALUES(?,?,?,?,?,?,?)", vals)
                    sid = core.q("SELECT id FROM j_sources WHERE url=?", (url[:300],))[0][0]
                    worker.fetch_now(sid)
                    msg = "已添加,抓取中"
            elif act == "src_fetch":
                worker.fetch_now(int(f["id"]))
                msg = "抓取中"
            elif act == "src_toggle":
                core.q("UPDATE j_sources SET enabled=1-enabled WHERE id=?", (f["id"],))
            elif act == "src_del":
                core.q("DELETE FROM j_sources WHERE id=?", (f["id"],))
            elif act == "topic_add":
                core.q("INSERT OR IGNORE INTO j_topics(name,kw,color) VALUES(?,?,?)",
                       (f["name"][:20], f["kw"][:200], f.get("color", "#2563eb")[:9]))
                aiworker.retopic()
            elif act == "topic_edit":
                core.q("UPDATE j_topics SET name=?,kw=?,color=? WHERE id=?",
                       (f["name"][:20], f["kw"][:200], f.get("color", "#2563eb")[:9], f["id"]))
                aiworker.retopic()
            elif act == "topic_del":
                core.q("DELETE FROM j_topics WHERE id=?", (f["id"],))
                aiworker.retopic()
            elif act == "topic_toggle":
                core.q("UPDATE j_topics SET enabled=1-enabled WHERE id=?", (f["id"],))
                aiworker.retopic()
            elif act == "retopic":
                aiworker.retopic()
                msg = "已重算"
            elif act == "params":
                for k, lo, hi in (("j_topic_max", 1, 10), ("j_page_chars", 400, 6000), ("j_daily_cap", 0, 2000),
                                  ("j_trans_daily", 0, 500), ("j_keep_days", 1, 365),
                                  ("j_img_max", 0, 100), ("j_img_mb", 50, 20000)):
                    try:
                        v = int(f.get(k, ""))
                        if lo <= v <= hi:
                            core.setk(k, v)
                    except ValueError:
                        pass
                msg = "已保存"
            elif act == "pin":
                core.q("UPDATE j_articles SET pinned=1-pinned WHERE id=?", (f["id"],))
            elif act == "ai_retry":
                core.q("UPDATE j_articles SET ai_state='todo',ai_err='' WHERE ai_state IN ('err','skip')")
                core.NOAI_UNTIL[0] = 0.0
                core.set_state(ai_err="")
                msg = "已重试"
            elif act == "trans_batch":
                msg = "已入队 %d 篇" % aiworker.trans_batch(int(f.get("n") or 10))
            elif act == "trans_retry":
                aiworker.retry_translation()
                msg = "已重试"
            elif act == "clean":
                worker.cleanup()
                msg = "已清理"
        except Exception as e:
            core.log.exception("Journalist 管理操作失败")
            msg = "失败:%s" % str(e)[:100]
    eid = request.args.get("edit")
    if eid:
        r = core.q("SELECT id,name,url,lang,interval_min,keep,enabled,selector FROM j_sources WHERE id=?",
                   (eid,))
        if r:
            s = r[0]
            return core.page("Journalist", ("<p>%s</p>" % esc(msg) if msg else "") + _src_form({
                "id": s[0], "name": s[1], "url": s[2], "lang": s[3], "interval": s[4],
                "keep": s[5], "enabled": s[6], "selector": s[7]}), "/admin")
    n = core.q("SELECT count(*),sum(ai_state='ok'),sum(ai_state='todo'),sum(ai_state IN ('err','skip')),"
               "sum(pinned),sum(trans_state='ok'),sum(trans_state='todo'),sum(trans_state='err') "
               "FROM j_articles")[0]
    par = {k: core.setting(k, int(v)) for k, v in core.DEFAULTS.items()}
    body = ("<p>%s</p>" % esc(msg) if msg else "")
    body += "<p>文章 %d · 可读 %d · 处理中 %d · 失败 %d</p>" % (
        n[0] or 0, n[1] or 0, n[2] or 0, n[3] or 0)
    body += "<p>抓取 %s · AI %s · 今日 %d/%d · 翻译 %d/%d%s</p>" % (
        "空闲" if core._state["fetch"] == "idle" else esc(core._state["fetch_src"]),
        "空闲" if core._state["ai"] == "idle" else "运行中",
        core.setting("j_ai_n", 0), par["j_daily_cap"], core.setting("j_trans_n", 0), par["j_trans_daily"],
        " · <span class='err'>AI 异常</span>" if core._state.get("ai_err") else "")
    rows = ""
    for s in core.q("SELECT id,name,url,lang,enabled,n_ok,n_err,last_fetch,last_err FROM j_sources ORDER BY id"):
        rows += ("<tr><td><b>%s</b></td><td class='tip'>%s</td><td>%s</td><td>%s</td><td class='tip'>%s</td>"
                 "<td><form method='post' style='display:inline'><input type='hidden' name='act' value='src_fetch'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>抓取</button></form> "
                 "<a href='/admin/journalist?edit=%d'>编辑</a> "
                 "<form method='post' style='display:inline'><input type='hidden' name='act' value='src_toggle'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>%s</button></form> "
                 "<form method='post' style='display:inline'><input type='hidden' name='act' value='src_del'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>删除</button></form>"
                 "</td></tr>"
                 % (esc(s[1]), esc(s[2][:50]), esc(s[3]), _status(s[4], s[1], s[8]),
                    time.strftime("%m-%d %H:%M", time.localtime(float(s[7]))) if s[7] else "—",
                    int(s[0]), int(s[0]), int(s[0]), "停用" if s[4] else "启用", int(s[0])))
    body += ("<h4>来源</h4><table><tr><th>名称</th><th>地址</th><th>语言</th><th>状态</th><th>上次</th><th></th></tr>"
             + (rows or "<tr><td colspan='6' class='tip'>无</td></tr>") + "</table>" + _src_form())
    tp = {r[0]: r for r in core.q("SELECT id,name,kw,enabled,color FROM j_topics")}
    trows = "".join(
        "<tr><td><form method='post' style='display:inline'><input type='hidden' name='act' value='topic_edit'>"
        "<input type='hidden' name='id' value='%d'><input name='name' value='%s' style='width:70px'>"
        "<input name='color' value='%s' style='width:70px'><input name='kw' value='%s' style='width:240px'>"
        "<button class='mini' type='submit'>保存</button></form></td><td>%d 篇</td>"
        "<td><form method='post' style='display:inline'><input type='hidden' name='act' value='topic_toggle'>"
        "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>%s</button></form> "
        "<form method='post' style='display:inline'><input type='hidden' name='act' value='topic_del'>"
        "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>删除</button></form></td></tr>"
        % (i, esc(r[1]), esc(r[4]), esc(r[2]), core.q(COUNT_IN_TOPIC, (i,))[0][0],
           i, "停用" if r[3] else "启用", i) for i, r in sorted(tp.items()))
    body += ("<h4>主题</h4><table><tr><th>名称/颜色/关键词</th><th>文章</th><th></th></tr>" + trows + "</table>"
             "<form method='post'><input type='hidden' name='act' value='topic_add'>"
             "<input name='name' placeholder='主题' style='width:70px'>"
             "<input name='color' value='#2563eb' style='width:70px'>"
             "<input name='kw' placeholder='关键词,逗号分隔' style='width:240px'>"
             "<button class='mini' type='submit'>添加</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='retopic'>"
             "<button class='mini' type='submit'>重算</button></form>")
    body += ("<h4>参数</h4><form method='post'><input type='hidden' name='act' value='params'>"
             "一文最多主题 <input name='j_topic_max' value='%d' style='width:40px'> · 每页字数 "
             "<input name='j_page_chars' value='%d' style='width:60px'> · 每日概要 "
             "<input name='j_daily_cap' value='%d' style='width:60px'> · 每日翻译 "
             "<input name='j_trans_daily' value='%d' style='width:50px'> · 保留天数 "
             "<input name='j_keep_days' value='%d' style='width:40px'> · 每篇图 "
             "<input name='j_img_max' value='%d' style='width:40px'> · 图片总量 "
             "<input name='j_img_mb' value='%d' style='width:60px'> MB"
             "<button class='mini' type='submit'>保存</button></form>"
             % tuple(par[k] for k in ("j_topic_max", "j_page_chars", "j_daily_cap", "j_trans_daily",
                                      "j_keep_days", "j_img_max", "j_img_mb")))
    body += ("<h4>维护</h4><p>"
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='ai_retry'>"
             "<button class='mini' type='submit'>重试 AI</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='trans_batch'>"
             "最近 <input name='n' value='10' style='width:40px'> 篇英文"
             "<button class='mini' type='submit'>翻译入队</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='trans_retry'>"
             "<button class='mini' type='submit'>重试翻译</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='clean'>"
             "<button class='mini' type='submit'>清理</button></form></p>")
    body += ("<h4>置顶</h4><table>" + "".join(
        "<tr><td>%s</td><td><form method='post' style='display:inline'>"
        "<input type='hidden' name='act' value='pin'><input type='hidden' name='id' value='%d'>"
        "<button class='mini' type='submit'>%s</button></form></td></tr>"
        % (esc((r[1] or r[0])[:50]), r[2], "取消置顶" if r[3] else "置顶")
        for r in core.q("SELECT title,title_zh,id,pinned FROM j_articles WHERE ai_state='ok' "
                        "ORDER BY pinned DESC, fetched DESC LIMIT 40")) + "</table>")
    return core.page("Journalist", body, "/admin")


bp.add_url_rule("/admin/journalist", "admin_journalist", _admin, methods=["GET", "POST"])
