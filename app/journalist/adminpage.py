# -*- coding: utf-8 -*-
"""/admin/journalist:来源(cfg 可编辑/可测试)、主题、参数、置顶、维护、翻译批量。
新增来源保存即自动抓首轮;「用此配置测试」只验证不入库。本页仅管理员可达,可含站点地址。"""
import json
import time
from html import escape as esc

from flask import request

from . import aiworker, core, sources, worker
from .core import bp

KINDS = ("rss", "page", "json")
COUNT_IN_TOPIC = "SELECT count(*) FROM j_articles WHERE (','||topics||',') LIKE '%,' || ? || ',%'"


def _form_state(f):
    return {"id": int(f.get("id") or 0), "name": f.get("name", ""), "lang": f.get("lang", "zh"),
            "keep": f.get("keep") or 30, "enabled": 1 if f.get("enabled") else 0}


def _src_form(s=None, cfg_txt=None, lang=None):
    s = s or {}
    en = (lang or s.get("lang") or "zh") == "en"
    pre = " ".join("<a href='/admin/journalist?preset=%s'>%s</a>" % (esc(k), esc(k)) for k in sources.PRESETS)
    return ("<h4>%s来源</h4><form method='post'>"
            "<input type='hidden' name='act' value='src_save'><input type='hidden' name='id' value='%d'>"
            "<p>名称 <input name='name' value='%s' style='width:140px'> 语言 <select name='lang'>"
            "<option value='zh'%s>中</option><option value='en'%s>英</option></select> "
            "每次采纳 <input name='keep' value='%s' style='width:50px'> 篇 "
            "<input type='checkbox' name='enabled' value='1'%s> 启用</p>"
            "<p>cfg 规则(JSON)<br><textarea name='cfg' rows='10' "
            "style='font-family:Consolas,monospace;font-size:13px;width:95%%'>%s</textarea></p>"
            "<button class='mini' type='submit'>保存</button> "
            "<button class='mini' name='test' value='1' type='submit'>用此配置测试(不入库)</button> "
            "<a href='/admin/journalist'>取消</a></form>"
            "<p class='tip'>载入预设(填表用,可改可删):%s</p>%s"
            % ("编辑" if s.get("id") else "添加", int(s.get("id") or 0), esc(s.get("name", "")),
               "" if not en else " selected", " selected" if en else "", s.get("keep", 30),
               " checked" if s.get("enabled", 1) else "",
               esc(cfg_txt or json.dumps(sources.PRESETS["page·新华网栏目(示例)"], ensure_ascii=False, indent=1)),
               pre, sources.CFG_HELP))


def _admin():
    if not core.admin_ok():
        return core.admin_login_page()
    msg, msg_html = "", ""
    if request.method == "POST":
        act = request.form.get("act", "")
        try:
            if act == "src_save" and request.form.get("test"):
                return core.page("Journalist 管理",
                                 "<p class='tip'>以下为测试结果(不入库,读者看不到)。确认无误后点「保存」;"
                                 "保存后自动抓取首轮;AI 处理完成后读者才可见。</p>"
                                 + sources.test_cfg(request.form.get("cfg", "{}"))
                                 + _src_form(_form_state(request.form), request.form.get("cfg", "{}")),
                                 "/admin")
            if act == "src_save":
                cfg = json.loads(request.form.get("cfg", "{}"))
                if cfg.get("kind") not in KINDS or not cfg.get("url"):
                    raise ValueError("cfg 需要 kind(rss/page/json) 与 url")
                f = request.form
                sid = int(f.get("id") or 0)          # "0" 是非空字符串(真值):必须转 int 再判断
                vals = (f.get("name", "来源")[:30], cfg["kind"], cfg["url"][:300],
                        json.dumps(cfg, ensure_ascii=False), f.get("lang", "zh"),
                        int(f.get("keep") or 30), 1 if f.get("enabled") else 0)
                if sid:
                    core.q("UPDATE j_sources SET name=?,kind=?,url=?,cfg=?,lang=?,keep=?,enabled=? WHERE id=?",
                           vals + (sid,))
                    msg = "来源已保存"
                else:
                    ex = core.q("SELECT id,name FROM j_sources WHERE kind=? AND url=?",
                                (cfg["kind"], cfg["url"][:300]))
                    if ex:
                        msg = "该地址已在来源列表中(%s),请用「编辑/测试」修改" % ex[0][1]
                    else:
                        core.q("INSERT INTO j_sources(name,kind,url,cfg,lang,keep,enabled)"
                               " VALUES(?,?,?,?,?,?,?)", vals)
                        sid = core.q("SELECT id FROM j_sources WHERE kind=? AND url=? ORDER BY id DESC LIMIT 1",
                                     (cfg["kind"], cfg["url"][:300]))[0][0]
                        worker.fetch_now(sid)      # 新来源立即抓首轮
                        msg = "来源已添加:已自动开始首轮抓取;AI 处理完成后读者才可见"
            elif act == "src_toggle":
                core.q("UPDATE j_sources SET enabled=1-enabled WHERE id=?", (request.form["id"],))
            elif act == "src_del":
                core.q("DELETE FROM j_sources WHERE id=?", (request.form["id"],))
            elif act == "src_fetch":
                worker.fetch_now(int(request.form["id"]))
                msg = "已触发(完成后刷新本页)"
            elif act == "topic_add":
                core.q("INSERT OR IGNORE INTO j_topics(name,kw,color) VALUES(?,?,?)",
                       (request.form["name"][:20], request.form["kw"][:200],
                        request.form.get("color", "#2563eb")[:9]))
                aiworker.retopic()
            elif act == "topic_edit":
                core.q("UPDATE j_topics SET name=?,kw=?,color=? WHERE id=?",
                       (request.form["name"][:20], request.form["kw"][:200],
                        request.form.get("color", "#2563eb")[:9], request.form["id"]))
                aiworker.retopic()
            elif act == "topic_del":
                core.q("DELETE FROM j_topics WHERE id=?", (request.form["id"],))
                aiworker.retopic()
            elif act == "topic_toggle":
                core.q("UPDATE j_topics SET enabled=1-enabled WHERE id=?", (request.form["id"],))
                aiworker.retopic()
            elif act == "retopic":
                aiworker.retopic()
                msg = "已按当前主题重算"
            elif act == "params":
                for k, lo, hi in (("j_topic_max", 1, 10), ("j_page_chars", 400, 6000), ("j_daily_cap", 0, 2000),
                                  ("j_trans_daily", 0, 500), ("j_keep_days", 1, 365),
                                  ("j_img_max", 0, 100), ("j_img_mb", 50, 20000)):
                    try:
                        v = int(request.form.get(k, ""))
                        if lo <= v <= hi:
                            core.setk(k, v)
                    except ValueError:
                        pass
                msg = "参数已保存"
            elif act == "pin":
                core.q("UPDATE j_articles SET pinned=1-pinned WHERE id=?", (request.form["id"],))
            elif act == "ai_retry":
                core.q("UPDATE j_articles SET ai_state='todo',ai_err='' WHERE ai_state IN ('err','skip')")
                core.NOAI_UNTIL[0] = 0.0
                core.set_state(ai_err="")
                msg = "已重新排队(AI 概要),并解除 AI 静默"
            elif act == "trans_batch":
                msg = "已入翻译队列 %d 篇" % aiworker.trans_batch(int(request.form.get("n") or 10))
            elif act == "trans_retry":
                aiworker.retry_translation()
                msg = "翻译失败项已重新排队"
            elif act == "clean":
                worker.cleanup()
                msg = "已清理"
        except Exception as e:
            core.log.exception("Journalist 管理操作失败")
            msg = "操作失败:%s" % str(e)[:120]
    eid, pre = request.args.get("edit"), request.args.get("preset")
    if eid:
        r = core.q("SELECT id,name,lang,keep,enabled,cfg FROM j_sources WHERE id=?", (eid,))
        if r:
            s = r[0]
            return core.page("Journalist 管理", ("<p class='tip'>%s</p>" % esc(msg) if msg else "")
                             + _src_form({"id": s[0], "name": s[1], "lang": s[2], "keep": s[3],
                                          "enabled": s[4]}, s[5]), "/admin")
    if pre in sources.PRESETS:
        return core.page("Journalist 管理", _src_form(
            None, json.dumps(sources.PRESETS[pre], ensure_ascii=False, indent=1),
            sources.PRESET_LANG.get(pre)), "/admin")
    rows = ""
    for s in core.q("SELECT id,name,kind,url,lang,enabled,n_ok,n_err,last_fetch,last_err FROM j_sources ORDER BY id"):
        rows += ("<tr><td><b>%s</b>%s</td><td>%s</td><td class='tip'>%s</td><td>%s</td><td>%d/%d</td>"
                 "<td class='tip'>%s%s</td>"
                 "<td><form method='post' style='display:inline'><input type='hidden' name='act' value='src_fetch'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>抓取</button></form> "
                 "<a href='/admin/journalist?edit=%d'>编辑/测试</a> "
                 "<form method='post' style='display:inline'><input type='hidden' name='act' value='src_toggle'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>%s</button></form> "
                 "<form method='post' style='display:inline'><input type='hidden' name='act' value='src_del'>"
                 "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>删</button></form></td></tr>"
                 % (esc(s[1]), "" if s[5] else " <span class='chip red'>停</span>", esc(s[2]), esc(s[3][:60]),
                    esc(s[4]), int(s[6] or 0), int(s[7] or 0),
                    time.strftime("%m-%d %H:%M", time.localtime(float(s[8]))) if s[8] else "—",
                    (" <span class='err'>%s</span>" % esc(s[9][:60])) if s[9] else "",
                    int(s[0]), int(s[0]), int(s[0]), "停" if s[5] else "启", int(s[0])))
    tp = {r[0]: r for r in core.q("SELECT id,name,kw,enabled,color FROM j_topics")}
    trows = "".join(
        "<tr><td><form method='post' style='display:inline'><input type='hidden' name='act' value='topic_edit'>"
        "<input type='hidden' name='id' value='%d'><input name='name' value='%s' style='width:70px'>"
        "<input name='color' value='%s' style='width:70px'><input name='kw' value='%s' style='width:240px'>"
        "<button class='mini' type='submit'>保存</button></form></td><td>%d 篇</td>"
        "<td><form method='post' style='display:inline'><input type='hidden' name='act' value='topic_toggle'>"
        "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>%s</button></form> "
        "<form method='post' style='display:inline'><input type='hidden' name='act' value='topic_del'>"
        "<input type='hidden' name='id' value='%d'><button class='mini' type='submit'>删</button></form></td></tr>"
        % (i, esc(r[1]), esc(r[4]), esc(r[2]), core.q(COUNT_IN_TOPIC, (i,))[0][0],
           i, "停" if not r[3] else "启", i) for i, r in sorted(tp.items()))
    n = core.q("SELECT count(*),sum(ai_state='ok'),sum(ai_state='todo'),sum(ai_state IN ('err','skip')),"
               "sum(pinned),sum(trans_state='ok'),sum(trans_state='todo'),sum(trans_state='err') FROM j_articles")[0]
    miss = sum(1 for (im,) in core.q("SELECT imgs FROM j_articles") for m in json.loads(im or "[]")
               if not m.get("ok") and m.get("why") != "limit")
    par = {k: core.setting(k, int(v)) for k, v in core.DEFAULTS.items()}
    body = ("<p class='tip'>%s</p>" % esc(msg) if msg else "") + msg_html
    body += ("<h3>Journalist</h3><p>文章 %d · AI 完成 %d / 待 %d / 失败·跳过 %d · 置顶 %d · "
             "对照译文 %d(待 %d · 败 %d) · 图片未下载 %d · 抓取:%s · AI:%s · 今日 AI %d/%d · 翻译 %d/%d%s</p>"
             % (n[0] or 0, n[1] or 0, n[2] or 0, n[3] or 0, n[4] or 0, n[5] or 0, n[6] or 0, n[7] or 0, miss,
                core._state["fetch"] + ("(%s)" % core._state["fetch_src"] if core._state["fetch"] != "idle" else ""),
                core._state["ai"] + ("(aid=%d)" % core._state["ai_aid"] if core._state["ai"] != "idle" else ""),
                core.setting("j_ai_n", 0), par["j_daily_cap"], core.setting("j_trans_n", 0), par["j_trans_daily"],
                "<br><span class='err'>%s</span>" % esc(core._state["ai_err"]) if core._state.get("ai_err") else ""))
    body += ("<h4>来源(规则是数据:每行一份 cfg,引擎无站点分支)</h4>"
             "<table><tr><th>名称</th><th>类型</th><th>地址</th><th>语言</th><th>成功/失败</th><th>上次</th><th></th></tr>"
             + (rows or "<tr><td colspan='7' class='tip'>尚无来源:先「载入预设」或直接添加</td></tr>")
             + "</table>" + _src_form())
    body += ("<h4>主题(关键词逗号分隔;英文文章按 AI 中文标题/概要/标签匹配)</h4>"
             "<table><tr><th>名称/颜色/关键词</th><th>文章数</th><th></th></tr>" + trows + "</table>"
             "<form method='post'><input type='hidden' name='act' value='topic_add'>"
             "<input name='name' placeholder='主题' style='width:70px'>"
             "<input name='color' value='#2563eb' style='width:70px'>"
             "<input name='kw' placeholder='关键词,关键词' style='width:240px'>"
             "<button class='mini' type='submit'>添加</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='retopic'>"
             "<button class='mini' type='submit'>按当前主题重算全部</button></form>")
    body += ("<h4>参数</h4><form method='post'><input type='hidden' name='act' value='params'>"
             "一文最多主题 <input name='j_topic_max' value='%d' style='width:50px'> · 每页约 "
             "<input name='j_page_chars' value='%d' style='width:60px'> 字 · 每日 AI 概要 "
             "<input name='j_daily_cap' value='%d' style='width:60px'> 篇 · 每日翻译 "
             "<input name='j_trans_daily' value='%d' style='width:50px'> 篇 · 保留 "
             "<input name='j_keep_days' value='%d' style='width:50px'> 天 · 每篇最多 "
             "<input name='j_img_max' value='%d' style='width:40px'> 图 · 图片总量 "
             "<input name='j_img_mb' value='%d' style='width:60px'> MB<button class='mini' type='submit'>保存</button></form>"
             % tuple(par[k] for k in ("j_topic_max", "j_page_chars", "j_daily_cap", "j_trans_daily",
                                      "j_keep_days", "j_img_max", "j_img_mb")))
    body += ("<h4>维护</h4><p>"
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='ai_retry'>"
             "<button class='mini' type='submit'>重试失败/跳过的 AI 概要</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='trans_batch'>"
             "为最近 <input name='n' value='10' style='width:40px'> 篇英文文章生成中英对照"
             "<button class='mini' type='submit'>入队</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='trans_retry'>"
             "<button class='mini' type='submit'>重试失败翻译</button></form> "
             "<form method='post' style='display:inline'><input type='hidden' name='act' value='clean'>"
             "<button class='mini' type='submit'>清理过期</button></form></p>"
             "<p class='tip'>AI Key 与 Assistant/Resource 共用(模型 = 管理页 ai_model);Journalist 单线程、"
             "概要篇间 1.5s / 翻译 3s;Key 未配置时概要保持待处理、翻译保持排队,每 10 分钟自动重试;"
             "只有 AI 处理完成的文章才对读者可见(未处理的读者页为空);Key 未配置时请在「通用」里配置后点「重试」。</p>")
    body += ("<h4>置顶</h4><table>" + "".join(
        "<tr><td>%s</td><td><form method='post' style='display:inline'>"
        "<input type='hidden' name='act' value='pin'><input type='hidden' name='id' value='%d'>"
        "<button class='mini' type='submit'>%s</button></form></td></tr>"
        % (esc((r[1] or r[0])[:50]), r[2], "取消置顶" if r[3] else "置顶")
        for r in core.q("SELECT title,title_zh,id,pinned FROM j_articles WHERE ai_state='ok' "
                        "ORDER BY pinned DESC, fetched DESC LIMIT 40")) + "</table>")
    return core.page("Journalist 管理", body, "/admin")


bp.add_url_rule("/admin/journalist", "admin_journalist", _admin, methods=["GET", "POST"])
