# -*- coding: utf-8 -*-
"""Journalist 公共层:全局对象、数据库、HTTP/JSON 工具、平台接口(已按平台源码核对)。
    db.dbq(db, sql, args) → rows
    logsetup.mklog(name, path=None):不传 path → 平台 DIR_LOG/app_journalist.log;本 App 传 DATA_DIR/journalist.log
    ai.ai_post(session, payload, timeout) → Response;自动补 model=管理页 ai_model;
        Key 未配置 → RuntimeError("AI Key 未配置(管理端→通用)")
    session.hold_page(key) key=App 名;session.current_user()/admin_ok()
    ui.shell(title, body, extra_head="") 自带 STYLE/FOOTER/hold_loc_js(按 URL 记滚动位置)
    ui.back_btn(path) / ui.login_page() / ui.admin_login_page()
"""
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from html import escape as esc

import requests
from flask import Blueprint

bp = Blueprint("journalist", __name__)

M = None            # appapi.build(meta) 命名空间
log = None
DB = None           # DATA_DIR/journalist.db
IMG_DIR = None      # DATA_DIR/img
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
NOAI_UNTIL = [0.0]  # AI 不可用(Key 未配置/无效)→ 静默到该时刻,之后自动重试
_state = {"fetch": "idle", "fetch_src": "", "ai": "idle", "ai_aid": 0, "ai_err": ""}
_etags = {}         # 列表地址 → (ETag, Last-Modified)

SCHEMA = """
CREATE TABLE IF NOT EXISTS j_sources(id INTEGER PRIMARY KEY, name TEXT, url TEXT UNIQUE, lang TEXT DEFAULT 'zh',
  interval_min INTEGER DEFAULT 30, keep INTEGER DEFAULT 10, enabled INTEGER DEFAULT 1,
  selector TEXT DEFAULT '', referer TEXT DEFAULT '', last_fetch REAL DEFAULT 0, last_ok REAL DEFAULT 0,
  n_ok INTEGER DEFAULT 0, n_err INTEGER DEFAULT 0, last_err TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS j_articles(id INTEGER PRIMARY KEY, src INTEGER, canon TEXT UNIQUE, url TEXT,
  title TEXT, title_zh TEXT DEFAULT '', lang TEXT, summary TEXT DEFAULT '', points TEXT DEFAULT '',
  tags TEXT DEFAULT '', topics TEXT DEFAULT '', published TEXT, fetched REAL, pages TEXT,
  text TEXT DEFAULT '', imgs TEXT DEFAULT '', lead_img TEXT DEFAULT '', content_src TEXT DEFAULT '',
  ai_state TEXT DEFAULT '', ai_err TEXT DEFAULT '', pinned INTEGER DEFAULT 0, npages INTEGER DEFAULT 1,
  trans TEXT DEFAULT '', trans_state TEXT DEFAULT '', trans_err TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS j_a_fetched ON j_articles(fetched);
CREATE INDEX IF NOT EXISTS j_a_ai ON j_articles(ai_state);
CREATE TABLE IF NOT EXISTS j_topics(id INTEGER PRIMARY KEY, name TEXT UNIQUE, kw TEXT,
  enabled INTEGER DEFAULT 1, color TEXT DEFAULT '#2563eb');
CREATE TABLE IF NOT EXISTS j_progress(uname TEXT, aid INTEGER, page INTEGER, ts REAL, PRIMARY KEY(uname,aid));
CREATE TABLE IF NOT EXISTS j_meta(k TEXT PRIMARY KEY, v TEXT);
"""

DEFAULTS = {"j_topic_max": "3", "j_page_chars": "1400", "j_daily_cap": "200", "j_trans_daily": "30",
            "j_keep_days": "30", "j_img_max": "30", "j_img_mb": "2048"}
DEFAULT_TOPICS = [("时政", "习近平,政治局,国务院,中央,会议,讲话", "#dc2626"),
                  ("教育", "教育,学校,学生,教师,高考,校园", "#2563eb"),
                  ("科技", "科技,人工智能,航天,火箭,卫星,创新,数字", "#7c3aed"),
                  ("经济", "经济,金融,市场,贸易,企业,消费,投资", "#059669"),
                  ("国际", "国际,外交,美国,欧洲,俄罗斯,联合国,访问,会谈", "#d97706"),
                  ("文化", "文化,电影,文学,艺术,图书,展览,非遗", "#db2777"),
                  ("体育", "体育,足球,篮球,奥运,比赛,冠军", "#0891b2")]

_sess = requests.Session()
_sess.headers.update(UA)


def init(api):
    """loader 调用:绑定命名空间、建库、旧版迁移(page/json → RSS,清空重来)、播种默认值/主题。"""
    global M, log, DB, IMG_DIR
    M = api
    DB = os.path.join(api.DATA_DIR, "journalist.db")
    IMG_DIR = os.path.join(api.DATA_DIR, "img")
    os.makedirs(IMG_DIR, exist_ok=True)
    try:
        log = api._mklog("app.journalist", os.path.join(api.DATA_DIR, "journalist.log"))
    except Exception:
        import logging
        log = logging.getLogger("app.journalist")
    c = sqlite3.connect(DB, timeout=30)
    tabs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    wiped = False
    if "j_articles" in tabs:
        if "lead_img" not in {r[1] for r in c.execute("PRAGMA table_info(j_articles)")}:
            c.execute("DROP TABLE j_articles")            # 旧结构 → 清空
            c.execute("DROP TABLE IF EXISTS j_progress")
            wiped = True
    if "j_sources" in tabs:
        cols = {r[1] for r in c.execute("PRAGMA table_info(j_sources)")}
        if "cfg" in cols or "kind" in cols:
            c.execute("DROP TABLE j_sources")             # 旧 page/json 来源 → 丢弃
    c.executescript(SCHEMA)
    c.execute("PRAGMA journal_mode=WAL")
    c.commit()
    c.close()
    if wiped:
        for fn in os.listdir(IMG_DIR):
            try:
                os.remove(os.path.join(IMG_DIR, fn))
            except OSError:
                pass
    for k, v in DEFAULTS.items():
        if not q("SELECT v FROM j_meta WHERE k=?", (k,)):
            q("INSERT OR REPLACE INTO j_meta VALUES(?,?)", (k, v))
    if not q("SELECT id FROM j_topics"):
        for n, kw, col in DEFAULT_TOPICS:
            q("INSERT OR IGNORE INTO j_topics(name,kw,color) VALUES(?,?,?)", (n, kw, col))


# ---------------- DB ----------------
def q(sql, args=()):
    """db.dbq(db, sql, args) → rows"""
    return M.dbq(DB, sql, tuple(args))


def setting(k, d):
    try:
        r = q("SELECT v FROM j_meta WHERE k=?", (k,))
        return int(r[0][0]) if r and r[0][0] else d
    except Exception:
        return d


def setk(k, v):
    q("INSERT OR REPLACE INTO j_meta VALUES(?,?)", (k, str(v)))


def bump(k, n=1):
    setk(k, setting(k, 0) + n)


def set_state(**kw):
    _state.update(kw)


# ---------------- HTTP / JSON ----------------
def get(url, timeout=20, referer=None, etag_key=None):
    hdr = {"Referer": referer} if referer else {}
    if etag_key and etag_key in _etags:
        e, lm = _etags[etag_key]
        if e:
            hdr["If-None-Match"] = e
        if lm:
            hdr["If-Modified-Since"] = lm
    r = _sess.get(url, headers=hdr, timeout=timeout)
    if etag_key and r.status_code == 200:
        _etags[etag_key] = (r.headers.get("ETag", ""), r.headers.get("Last-Modified", ""))
    return r


def html_text(r):
    if r.encoding in (None, "ISO-8859-1"):
        r.encoding = r.apparent_encoding
    return r.text


def json_text(t):
    """JSONP/赋值包装 → JSON:callback({...}) / var x = {...}; / 直接 JSON。"""
    t = t.strip()
    if t[:1] in "[{":
        return t
    cands = [i for i in (t.find("{"), t.find("[")) if i >= 0]
    if not cands:
        raise ValueError("响应里没有 JSON")
    s = min(cands)
    return t[s:max(t.rfind("}"), t.rfind("]")) + 1]


def parse_json(t):
    return json.loads(json_text(t))


def dig(obj, path):
    cur = obj
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(cur, list) and part.isdigit():
            cur = cur[int(part)] if int(part) < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def auto_list(j):
    if isinstance(j, list):
        return j
    if isinstance(j, dict):
        for k in ("data", "list", "items", "result", "rows", "articles", "dataList"):
            v = j.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                for kk in ("list", "items", "rows"):
                    if isinstance(v.get(kk), list):
                        return v[kk]
    return []


def walk(o, depth=0, key=""):
    """深度 ≤4 的全部字符串 (键, 值);用于自动识别字段。"""
    if depth > 4:
        return
    if isinstance(o, dict):
        for k, v in o.items():
            yield from walk(v, depth + 1, k)
    elif isinstance(o, list):
        for v in o[:30]:
            yield from walk(v, depth + 1, key)
    elif isinstance(o, str) and o.strip():
        yield key, o.strip()


def date_str(v):
    if isinstance(v, (int, float)) and v > 10 ** 9:
        return datetime.fromtimestamp(v / 1000 if v > 10 ** 11 else v).strftime("%Y-%m-%d %H:%M")
    return str(v or "")[:30]


KEY_CONTENT = re.compile(r"content|body|html|text|article|detail|richtext", re.I)
KEY_TITLE = re.compile(r"^(title|name|subject|headline)$", re.I)
KEY_DATE = re.compile(r"publish|pubtime|pub_time|time$|date|created", re.I)


def pick(j, field, key_re, want_html, maxlen=0):
    """字段名优先;否则按 键名匹配 + 含 <p 加分 + 长度 自动挑最像的字符串。"""
    if field:
        v = dig(j, field)
        if isinstance(v, str) and v.strip():
            return v.strip()
    best, bs = "", -1
    for k, s in walk(j):
        if maxlen and len(s) > maxlen:
            continue
        if not want_html and "<" in s and len(s) > 200:
            continue
        sc = len(s) + (400 if want_html and ("<p" in s or "<br" in s) else 0) \
            + (300 if key_re.search(k or "") else 0)
        if sc > bs:
            best, bs = s, sc
    return best


# ---------------- 平台接口 ----------------
def current_user():
    try:
        return M.current_user() or ""
    except Exception:
        return ""


def admin_ok():
    try:
        return bool(M.admin_ok())
    except Exception:
        return False


def login_page():
    try:
        return M.login_page()
    except Exception:
        return page("登录", "<p>请先登录后使用 Journalist。</p>", "")


def admin_login_page():
    try:
        return M.admin_login_page()
    except Exception:
        return page("登录", "<p>请以管理员身份登录。</p>", "")


def hold():
    """session.hold_page(key),key 为 App 名(与 dictionary 的 hold_page("dictionary") 一致)。"""
    try:
        M.hold_page("journalist")
    except Exception:
        pass


def page(title, body, back="/home", head=""):
    """ui.shell(title, body, extra_head) 自带 STYLE/FOOTER/hold_loc_js;shell 不可用 → 内置极简页。"""
    try:
        bb = M.back_btn(back) if back else ""
    except Exception:
        bb = ""
    try:
        return M.shell(title, bb + body, head)
    except Exception:
        log.exception("ui.shell 失败,使用内置页壳")
        return ("<!doctype html><html><head><meta charset='utf-8'>%s%s"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>%s</title></head><body>%s%s</body></html>"
                % (getattr(M, "STYLE", ""), head, esc(title), bb + body, getattr(M, "FOOTER", "")))


def ai_call(prompt, max_tokens=800, temperature=0.3, timeout=90):
    """ai.ai_post(_sess, payload, timeout) → 文本。Key 未配置/401/403 → RuntimeError("nokey:…")。"""
    payload = {"messages": [{"role": "user", "content": prompt}],
               "temperature": temperature, "max_tokens": max_tokens}
    try:
        resp = M.ai_post(_sess, payload, timeout)
    except RuntimeError as e:                      # ai.py:AI Key 未配置(管理端→通用)
        if "未配置" in str(e):
            raise RuntimeError("nokey:" + str(e)[:80]) from None
        raise RuntimeError("AI 调用失败:%s" % str(e)[:100])
    except Exception as e:
        raise RuntimeError("AI 调用失败:%s" % str(e)[:100])
    code = getattr(resp, "status_code", 0)
    text = str(getattr(resp, "text", ""))
    if code in (401, 403):
        raise RuntimeError("nokey:HTTP %d %s" % (code, text[:80]))
    try:
        resp.raise_for_status()
    except Exception:
        raise RuntimeError("AI HTTP %s:%s" % (code, text[:120]))
    try:
        return resp.json()["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("AI 返回格式异常:%s" % text[:120])


def noai():
    return time.time() < NOAI_UNTIL[0]


def dict_search(word, user=""):
    """Dictionary 联动(只读):app.dictionary.importer.search(q, cap, book_ids) → [(词头, 释义HTML, 书名)];
    book_ids 沿用该用户在 /dictionary/settings 的选择(main.prefs_get(u)[0])。只调用已加载模块。"""
    dim = sys.modules.get("app.dictionary.importer")
    if dim is None or not callable(getattr(dim, "search", None)):
        return []
    sel = None
    dm = sys.modules.get("app.dictionary.main")
    if dm and user and callable(getattr(dm, "prefs_get", None)):
        try:
            sel = dm.prefs_get(user)[0]
        except Exception:
            sel = None
    try:
        return [list(r) for r in dim.search(word, cap=6, book_ids=sel)]
    except Exception:
        return []
