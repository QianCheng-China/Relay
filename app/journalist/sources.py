# -*- coding: utf-8 -*-
"""来源解析与抓取。规则全部是每源 cfg(JSON) —— 引擎零站点分支;PRESETS 只是填表数据。
硬约束:入库前剥掉正文中的全部 <a>(只留文字),图片全部本地化,学生只能看到文本+图片。"""
import json
import re
import time
import xml.etree.ElementTree as ET
from html import escape as esc, unescape
from urllib.parse import urljoin, urlparse

from . import core, textproc

A_TAG = re.compile(r"<a\b[^>]*>(.*?)</a\s*>", re.I | re.S)   # 入库前剥掉正文中的链接,只留文字

PRESETS = {
    "page·新华网栏目(示例)": {"kind": "page", "url": "https://www.news.cn/politics/", "interval_min": 30},
    "page·China Daily 栏目(示例)": {"kind": "page", "url": "https://www.chinadaily.com.cn/china",
                                "interval_min": 30},
    "json·学习强国要闻": {"kind": "json", "url": "https://www.xuexi.cn/lgdata/1crqb964p71.json",
                       "f_url": "url", "f_title": "title", "f_date": "publishTime", "f_id": "itemId",
                       "f_type": "type", "type_ok": "tuwen",
                       "detail_url": "https://boot-source.xuexi.cn/data/app/{id}.js",
                       "referer": "https://www.xuexi.cn/", "interval_min": 360,
                       "content_field": "content", "title_field": "title",
                       "date_field": "publish_time", "tags_field": "key_word"},
    "rss·示例(改地址)": {"kind": "rss", "url": "https://example.com/feed.xml", "interval_min": 30},
}
PRESET_LANG = {"page·China Daily 栏目(示例)": "en"}      # 预设建议的语言(填表用)
CFG_HELP = ("<table class='tip'><tr><th>键</th><th>用于</th><th>说明</th></tr>"
            "<tr><td>kind,url,referer,interval_min</td><td>全部</td><td>rss/page/json;列表地址;Referer 可用 {id} {url};间隔分钟(默认 30)</td></tr>"
            "<tr><td>link_include,link_exclude,link_hosts</td><td>page</td><td>文章 URL 正则(留空=通用评分:日期路径加分,栏目/视频/图集扣分);"
            "link_hosts=允许的其它主机,逗号分隔(默认只收列表页同主机的链接)</td></tr>"
            "<tr><td>container</td><td>page</td><td>正文容器 #id/.class/tag;留空=全页密度聚类</td></tr>"
            "<tr><td>list_path</td><td>json</td><td>列表点路径;留空=自动找 data/list/items/result/rows</td></tr>"
            "<tr><td>f_url,f_title,f_date,f_id,f_type,type_ok,url_template</td><td>json</td><td>字段名;type 不在 type_ok 内跳过;无 url 时用 {id} 拼</td></tr>"
            "<tr><td>detail_url,follow_field</td><td>json/page</td><td>详情数据地址模板({id}/{url});响应自动剥 callback(...)/赋值包装;"
            "follow_field 的值是正文数据地址,再取一次</td></tr>"
            "<tr><td>content_field,title_field,date_field,tags_field</td><td>详情 JSON</td><td>留空=自动识别(键名 + 含 &lt;p 加分);tags_field 的值并入初始标签</td></tr>"
            "<tr><td>img_base</td><td>json</td><td>正文里相对图片地址的基准;留空=文章 URL</td></tr></table>")


def parse_feed(text):
    root = ET.fromstring(text)
    items = []

    def g(e, *names):
        for n in names:
            v = e.find(n)
            if v is not None and (v.text or "").strip():
                return v.text.strip()
        return ""
    if root.tag.lower().endswith("rss"):
        for it in root.iter("item"):
            items.append({"url": g(it, "link"), "title": g(it, "title"),
                          "date": g(it, "pubDate", "{http://purl.org/dc/elements/1.1/}date"),
                          "html": g(it, "{http://purl.org/rss/1.0/modules/content/}encoded",
                                    "description"), "id": ""})
    else:
        A = "{http://www.w3.org/2005/Atom}"
        for e in root.iter(A + "entry"):
            link = next((l.get("href", "") for l in e.iter(A + "link")
                         if l.get("rel", "alternate") == "alternate"), "")
            items.append({"url": link, "title": g(e, A + "title"),
                          "date": g(e, A + "published", A + "updated"), "html": "", "id": ""})
    return [i for i in items if i["url"]]


def _score(path):
    s = 5 if re.search(r"/(20\d{2})[/-]?(\d{2})[/-]?(\d{2})", path) else 0
    if re.search(r"article|news|detail|content|/\d{5,}", path, re.I):
        s += 2
    if re.search(r"/(tag|category|search|author|video|photo|live|special|topic|index|list)", path, re.I):
        s -= 5
    return s


def list_links(html_text, base, include="", exclude="", limit=60, extra_hosts=""):
    seen, out = set(), []
    hosts = {urlparse(base).netloc} | {h.strip() for h in (extra_hosts or "").split(",") if h.strip()}
    inc = re.compile(include, re.I) if include else None
    exc = re.compile(exclude, re.I) if exclude else None
    for m in re.finditer(r"<a\b[^>]*href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>", html_text, re.I | re.S):
        u = urljoin(base, unescape(m.group(1).strip())).split("#")[0]
        p = urlparse(u)
        if p.scheme not in ("http", "https") or p.netloc not in hosts:
            continue
        if re.search(r"\.(jpg|jpeg|png|gif|webp|pdf|zip|css|js|ico|xml|mp4)$", p.path, re.I):
            continue
        if u in seen:
            continue
        if inc and not inc.search(u):
            continue
        if not inc and _score(p.path) < 0:
            continue
        if exc and exc.search(u):
            continue
        seen.add(u)
        out.append(u)
        if len(out) >= limit:
            break
    return out


def parse_list_json(j, cfg):
    lst = core.dig(j, cfg["list_path"]) if cfg.get("list_path") else core.auto_list(j)
    out = []
    for it in (lst if isinstance(lst, list) else []):
        if not isinstance(it, dict):
            continue
        if cfg.get("f_type") and cfg.get("type_ok") and \
                str(core.dig(it, cfg["f_type"]) or "") not in str(cfg["type_ok"]).split("|"):
            continue
        url = str(core.dig(it, cfg["f_url"]) or "") if cfg.get("f_url") else ""
        iid = str(core.dig(it, cfg["f_id"]) or "") if cfg.get("f_id") else ""
        if not url and iid and cfg.get("url_template"):
            url = cfg["url_template"].replace("{id}", iid)
        if not url:
            continue
        out.append({"url": url, "id": iid,
                   "title": str(core.dig(it, cfg["f_title"]) or "")[:200] if cfg.get("f_title") else "",
                   "date": core.date_str(core.dig(it, cfg["f_date"])) if cfg.get("f_date") else "",
                   "html": ""})
    out.sort(key=lambda x: x["date"], reverse=True)
    return out


def list_items(cfg, limit):
    """按 cfg 取列表。返回 (items | None(=304 未修改), HTTP 状态)。"""
    kind, url = cfg.get("kind", "page"), cfg["url"]
    ref = cfg.get("referer")
    if kind == "rss":
        r = core.get(url, 25, ref, etag_key=url)
        if r.status_code == 304:
            return None, 304
        return (parse_feed(core.html_text(r)) if r.status_code == 200 else []), r.status_code
    if kind == "json":
        r = core.get(url, 90, ref, etag_key=url)
        if r.status_code == 304:
            return None, 304
        r.encoding = "utf-8"
        return (parse_list_json(core.parse_json(r.text), cfg) if r.status_code == 200 else []), r.status_code
    r = core.get(url, 25, ref)
    links = list_links(core.html_text(r), url, cfg.get("link_include", ""), cfg.get("link_exclude", ""),
                       limit, cfg.get("link_hosts", "")) if r.status_code == 200 else []
    return [{"url": u, "id": "", "title": "", "date": "", "html": ""} for u in links], r.status_code


def _ref(cfg, it):
    iid = str(it.get("id") or "")
    return (cfg.get("referer") or "").replace("{id}", iid).replace("{url}", it["url"]) or None


def _tags_of(j, cfg):
    v = core.dig(j, cfg["tags_field"]) if cfg.get("tags_field") else None
    if isinstance(v, str):
        return [t.strip() for t in re.split(r"[,，;；\s]+", v) if t.strip()][:8]
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()][:8]
    return []


def fetch_item(cfg, it):
    """单篇文章:RSS 全文直取 → 详情 JSON(detail_url + 自动识别,可 follow)→ 文章页(+container)。
    返回 {"title","date","content","tags"}。"""
    iid = str(it.get("id") or "")
    tpl = lambda t: (t or "").replace("{id}", iid).replace("{url}", it["url"])
    ref = _ref(cfg, it)
    if it.get("html") and len(textproc.txt(it["html"])) >= 200:
        return {"title": it.get("title", ""), "date": it.get("date", ""),
                "content": it["html"], "tags": []}
    if cfg.get("detail_url"):
        r = core.get(tpl(cfg["detail_url"]), 25, ref)
        if r.status_code != 200:
            raise RuntimeError("detail HTTP %d" % r.status_code)
        r.encoding = "utf-8"
        j0 = core.parse_json(r.text)
        jf = j0
        if cfg.get("follow_field"):
            u2 = core.dig(j0, cfg["follow_field"])
            if not (isinstance(u2, str) and u2.startswith("http")):
                raise RuntimeError("follow_field 不是 URL")
            r2 = core.get(u2, 25, ref)
            if r2.status_code != 200:
                raise RuntimeError("follow HTTP %d" % r2.status_code)
            r2.encoding = "utf-8"
            jf = core.parse_json(r2.text)
        title = core.pick(j0, cfg.get("title_field"), core.KEY_TITLE, False, 120) or it.get("title", "")
        date = core.pick(j0, cfg.get("date_field"), core.KEY_DATE, False, 40) or it.get("date", "")
        content = core.pick(jf, cfg.get("content_field"), core.KEY_CONTENT, True) \
            or core.pick(j0, cfg.get("content_field"), core.KEY_CONTENT, True)
        if len(content) < 100:
            raise RuntimeError("正文字段未找到(键=%s)"
                               % ",".join(list(jf)[:15] if isinstance(jf, dict) else [type(jf).__name__]))
        return {"title": title, "date": date, "content": content,
                "tags": _tags_of(jf, cfg) or _tags_of(j0, cfg)}
    r = core.get(it["url"], 25, ref)
    if r.status_code != 200:
        raise RuntimeError("HTTP %d" % r.status_code)
    page = core.html_text(r)
    body, _t = textproc.extract_body(textproc.cut_container(page, cfg.get("container")))
    title = it.get("title", "")
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        title = textproc.txt(m.group(1))[:120] if m else ""
    return {"title": title, "date": it.get("date", ""), "content": body, "tags": []}


def canon(u):
    p = urlparse(u)
    qs = "&".join(k for k in p.query.split("&") if k and not k.startswith(("utm_", "from=", "spm=")))
    return (p.netloc + p.path + ("?" + qs if qs else ""))[:200]


def fetch_article(sid, sname, lang, cfg, it):
    d = fetch_item(cfg, it)
    # 学生只能看到文本+图片:入库前剥掉正文中的全部 <a>(保留文字),外站地址不进入任何读者页面
    content = A_TAG.sub(r"\1", textproc.ensure_html(d["content"]))
    body, meta = textproc.localize(content, cfg.get("img_base") or it["url"],
                                   referer=_ref(cfg, it) or it["url"])
    pages = textproc.paginate(body)
    text = textproc.txt(body)[:20000]
    if len(text) < 80:
        raise RuntimeError("正文过短(%d 字)" % len(text))
    if core.q("SELECT 1 FROM j_articles WHERE canon=?", (canon(it["url"]),)):
        return
    core.q("INSERT OR IGNORE INTO j_articles(src,canon,url,title,lang,published,fetched,pages,text,imgs,"
           "npages,ai_state,tags) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (sid, canon(it["url"]), it["url"], d["title"][:200], lang, d["date"], time.time(),
            json.dumps(pages, ensure_ascii=False), text, json.dumps(meta, ensure_ascii=False),
            len(pages), "todo", json.dumps(d["tags"], ensure_ascii=False)))
    core.log.info("抓取 %s [%d页 %d图 %d字] %s", sname, len(pages),
                  sum(1 for m in meta if m["ok"]), len(text), d["title"][:40])


def fetch_source(sid):
    """抓一轮:列表 → 未入库的前 keep 条 → 文章。返回新文章数;失败抛异常(调用方记 last_err)。"""
    s = core.q("SELECT name,lang,keep,cfg FROM j_sources WHERE id=?", (sid,))[0]
    sname, lang, keep = s[0], s[1] or "zh", int(s[2] or 30)
    cfg = json.loads(s[3] or "{}")
    core.set_state(fetch="running", fetch_src=sname)
    items, status = list_items(cfg, keep * 2)
    if items is None:                                   # 304 未修改
        core.q("UPDATE j_sources SET last_fetch=?,last_ok=? WHERE id=?", (time.time(), time.time(), sid))
        return 0
    if status != 200:
        raise RuntimeError("列表 HTTP %d" % status)
    have = {r[0] for r in core.q("SELECT canon FROM j_articles WHERE src=?", (sid,))}
    n = 0
    for it in items[:keep]:
        if canon(it["url"]) in have:
            continue
        try:
            fetch_article(sid, sname, lang, cfg, it)
            n += 1
        except Exception as e:
            core.log.warning("文章失败 %s: %s", it["url"][:80], str(e)[:80])
    core.q("UPDATE j_sources SET last_fetch=?,last_ok=?,n_ok=n_ok+?,last_err='' WHERE id=?",
           (time.time(), time.time(), n, sid))
    return n


def test_cfg(cfg_txt):
    """管理页"用此配置测试":不写库、不下载图片。返回 HTML 片段(仅管理页可见)。"""
    try:
        cfg = json.loads(cfg_txt or "{}")
        items, status = list_items(cfg, 8)
        if items is None:
            return "<p class='tip'>HTTP 304(未修改,缓存有效)</p>"
        out = "<p>%s · HTTP %d · 列表 %d 条" % (esc(str(cfg.get("kind", "?"))), status, len(items))
        if not items:
            return out + "<br>未取到条目:检查地址 / list_path / 字段名 / link_include / link_hosts</p>"
        out += "<br>前 3 条标题:" + "".join("<div class='tip'>%s</div>" % esc(i["title"][:40] or "(无标题)")
                                            for i in items[:3]) + "</p>"
        d = fetch_item(cfg, items[0])
        body, meta = textproc.localize(A_TAG.sub(r"\1", textproc.ensure_html(d["content"])),
                                       cfg.get("img_base") or items[0]["url"], dry=True)
        text = textproc.txt(body)
        out += ("<p>首篇正文:<b>%s</b> · %s · 标签 %s · %d 字 · &lt;p&gt; %d · 图 %d · 预计 %d 页"
                "<br><span class='tip'>%s…</span></p>"
                % (esc(d["title"][:50]), esc(d["date"][:16]), esc(",".join(d["tags"])[:40]), len(text),
                   len(textproc.P.findall(body)), len(meta), len(textproc.paginate(body)), esc(text[:200])))
        if len(text) < 300:
            out += "<p class='err'>正文偏短:page 源请填 container / link_include;json 源请看键名填 content_field。</p>"
        return out
    except Exception as e:
        return "<p class='err'>失败:%s</p>" % esc(str(e)[:200])
