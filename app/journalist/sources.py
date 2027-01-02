# -*- coding: utf-8 -*-
"""RSS 抓取引擎:只认 RSS/Atom,站点差异仅允许出现在可选 selector。
正文三级:T1 feed 正文(content:encoded/description)≥600 字 → T2 文章页提取 → T3 短 feed 正文兜底。
图片:enclosure 为封面;正文图本地化;入库前剥正文 <a>。<category> 作初始标签。
日期统一为 'YYYY-MM-DD HH:MM'(读者页"今日"按此匹配)。"""
import json
import re
import time
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from . import core, textproc

A_TAG = re.compile(r"<a\b[^>]*>(.*?)</a\s*>", re.I | re.S)
CUT = re.compile(r"(阅读全文|查看全文|详情|read more|continue reading|\[\s*\.\.\.\s*\]|…)\s*$", re.I)
BROKEN_ENT = re.compile(r"#819[45];")              # 源站损坏实体(如中新网 "#8195;")
ATOM = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}encoded"


def _clean(s):
    return BROKEN_ENT.sub(" ", s or "")


def _norm_date(s):
    """RFC 822 / ISO → 'YYYY-MM-DD HH:MM';无法解析 → 原文前 30 字。"""
    try:
        return parsedate_to_datetime(s).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return (s or "")[:30]


def _raw(e, name):
    v = e.find(name)
    return (v.text or "").strip() if v is not None else ""


def _t(e, *names):
    for n in names:
        v = e.find(n)
        if v is not None:
            s = "".join(v.itertext()).strip()
            if s:
                return s
    return ""


def _img_enc(m):
    t = (m.get("type") or "").lower()
    u = m.get("url") or ""
    return u if (t.startswith("image") or (not t and re.search(r"\.(jpe?g|png|gif|webp)$", u, re.I))) else ""


def _cats(e, atom=False):
    out = []
    for c in e.iter(ATOM + "category" if atom else "category"):
        t = (c.get("term") or "").strip() if atom else "".join(c.itertext()).strip()
        if t:
            out.append(t[:12])
    return out[:8]


def parse_feed(data):
    """RSS 2.0 / Atom(bytes)→ [{guid,url,title,date,html,imgs,cats}]。无条目抛 ValueError。"""
    root = ET.fromstring(data)
    items = []
    if root.find("channel") is not None:
        for it in root.iter("item"):
            items.append({
                "guid": _raw(it, "guid"),
                "url": _raw(it, "link") or _raw(it, "guid"),
                "title": _t(it, "title"),
                "date": _norm_date(_t(it, "pubDate", "{http://purl.org/dc/elements/1.1/}date")),
                "html": _clean(_raw(it, CONTENT) or _raw(it, "description")),
                "imgs": [u for u in (_img_enc(m) for m in it.findall("enclosure")) if u],
                "cats": _cats(it)})
    else:
        for e in root.iter(ATOM + "entry"):
            link = next((l.get("href", "") for l in e.iter(ATOM + "link")
                         if l.get("rel", "alternate") == "alternate"), "")
            html = ""
            c = e.find(ATOM + "content")
            if c is not None:
                div = c.find(ATOM + "div")
                html = ET.tostring(div, encoding="unicode") if (c.get("type") == "xhtml" and div is not None) \
                    else (c.text or "")
            if not html.strip():
                s = e.find(ATOM + "summary")
                html = (s.text or "") if s is not None else ""
            items.append({"guid": _raw(e, ATOM + "id"), "url": link, "title": _t(e, ATOM + "title"),
                          "date": _norm_date(_t(e, ATOM + "published", ATOM + "updated")),
                          "html": _clean(html.strip()), "imgs": [], "cats": _cats(e, True)})
    items = [i for i in items if i["url"]]
    if not items:
        raise ValueError("RSS 无条目")
    return items


def _content(item, cfg):
    """正文三级获取。返回 (HTML, 'feed'|'page');都失败抛异常。"""
    h = item.get("html") or ""
    n = len(textproc.txt(h))
    if n >= 600:
        return h, "feed"
    page = None
    try:
        r = core.get(item["url"], 25, cfg.get("referer") or None)
        if r.status_code == 200:
            page = core.html_text(r)
    except Exception:
        pass
    if page:
        body, _ = textproc.extract_body(textproc.cut_container(page, cfg.get("selector")))
        if len(textproc.txt(body)) >= 200:
            return body, "page"
    if n >= 150 and not CUT.search(textproc.txt(h)[-60:]):
        return h, "feed"
    raise RuntimeError("未获取到正文" + ("" if page else "(页面不可达)"))


def fetch_article(sid, sname, lang, cfg, item):
    html, src = _content(item, cfg)
    ref = cfg.get("referer") or item["url"]
    html = A_TAG.sub(r"\1", textproc.ensure_html(html))
    body, meta = textproc.localize(html, item["url"], referer=ref)
    lead = ""
    for u in item["imgs"][:1]:
        ok, local, _w, _h = textproc.save_img(u, ref)
        if ok:
            lead = local
            break
    pages = textproc.paginate(body)
    text = textproc.txt(body)[:20000]
    if len(text) < 80:
        raise RuntimeError("正文过短(%d 字)" % len(text))
    canon = item["guid"] or item["url"]
    if core.q("SELECT 1 FROM j_articles WHERE canon=?", (canon,)):
        return
    core.q("INSERT OR IGNORE INTO j_articles(src,canon,url,title,lang,published,fetched,pages,text,imgs,"
           "lead_img,content_src,npages,ai_state,tags) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
           (sid, canon, item["url"], item["title"][:200], lang, item["date"][:30], time.time(),
            json.dumps(pages, ensure_ascii=False), text, json.dumps(meta, ensure_ascii=False),
            lead, src, len(pages), "todo", json.dumps(item["cats"], ensure_ascii=False)))
    core.log.info("抓取 %s [%s %d页 %d图 %d字] %s", sname, src, len(pages),
                  sum(1 for m in meta if m["ok"]), len(text), item["title"][:40])


def fetch_source(sid):
    """抓一轮:RSS → 未入库条目(至多 keep 篇)→ 三级正文 → 入库。返回新文章数;失败抛异常。"""
    s = core.q("SELECT name,url,lang,keep,selector,referer FROM j_sources WHERE id=?", (sid,))[0]
    sname, keep = s[0], int(s[3] or 10)
    cfg = {"selector": s[4] or "", "referer": s[5] or ""}
    core.set_state(fetch="running", fetch_src=sname)
    r = core.get(s[1], 30, cfg["referer"] or None, etag_key="feed:%d" % sid)
    if r.status_code == 304:
        core.q("UPDATE j_sources SET last_fetch=?,last_ok=? WHERE id=?", (time.time(), time.time(), sid))
        return 0
    if r.status_code != 200:
        raise RuntimeError("HTTP %d" % r.status_code)
    items = parse_feed(r.content)
    have = {x[0] for x in core.q("SELECT canon FROM j_articles WHERE src=?", (sid,))}
    n = tried = 0
    for it in items:
        if n >= keep or tried >= keep * 2:
            break
        if (it["guid"] or it["url"]) in have:
            continue
        tried += 1
        try:
            fetch_article(sid, sname, s[2] or "zh", cfg, it)
            n += 1
        except Exception as e:
            core.log.warning("文章失败 %s: %s", it["url"][:80], str(e)[:80])
    core.q("UPDATE j_sources SET last_fetch=?,last_ok=?,n_ok=n_ok+?,last_err='' WHERE id=?",
           (time.time(), time.time(), n, sid))
    return n


def test_feed(url, selector="", referer=""):
    """管理页测试:拉取并解析,不入库、不下图。返回一行文本。"""
    try:
        r = core.get(url, 30, referer or None)
        if r.status_code != 200:
            return "HTTP %d" % r.status_code
        items = parse_feed(r.content)
        out = "条目 %d" % len(items)
        try:
            html, src = _content(items[0], {"selector": selector, "referer": referer})
            out += " · 首篇「%s」正文 %s · %d 字" % (items[0]["title"][:20], src, len(textproc.txt(html)))
        except Exception as e:
            out += " · 首篇正文失败:%s" % str(e)[:60]
        return out
    except Exception as e:
        return "失败:%s" % str(e)[:120]
