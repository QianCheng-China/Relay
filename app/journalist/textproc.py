# -*- coding: utf-8 -*-
"""文本处理:正文提取(密度聚类 + 可选容器)、分页、图片本地化、纯文本。无任何站点分支。"""
import hashlib
import io
import os
import re
from html import escape, unescape
from urllib.parse import urljoin

from . import core

NOISE = re.compile(r"<(script|style|nav|header|footer|aside|iframe|form|noscript|svg|audio|video)\b.*?</\1\s*>",
                   re.I | re.S)
COMMENT = re.compile(r"<!--.*?-->", re.S)           # 含 <!--{audio:0}--> 之类媒体占位
P = re.compile(r"<p\b[^>]*>(.*?)</p\s*>", re.I | re.S)
A = re.compile(r"<a\b[^>]*>(.*?)</a\s*>", re.I | re.S)
TAG = re.compile(r"<[^>]+>")
WS = re.compile(r"\s+")
IMG = re.compile(r"<img\b[^>]*>", re.I)
SRC = re.compile(r"""(data-original|data-src|data-lazy-src|data-url|src)\s*=\s*["']([^"']+)["']""", re.I)
DIM = re.compile(r"""(width|height)\s*=\s*["']?(\d+)""", re.I)
UNIT = re.compile(r"<(figure|blockquote|ul|ol|table|pre)\b.*?</\1\s*>", re.I | re.S)
BLOCK = re.compile(r"<(p|h[1-6]|figure|blockquote|ul|ol|table|pre|hr)\b", re.I)


def txt(s):
    return WS.sub(" ", unescape(TAG.sub(" ", s or ""))).strip()


def _good(inner):
    t = txt(inner)
    if len(t) < 40:
        return False
    return sum(len(txt(x)) for x in A.findall(inner)) / max(1, len(t)) < 0.35


def extract_body(html):
    """去噪(含注释)→ 正文 p 密度聚类(间距<4000 归簇,取文本最长簇)。返回 (HTML, 纯文本)。"""
    h = COMMENT.sub(" ", NOISE.sub(" ", html))
    good = [(m.start(), m.end()) for m in P.finditer(h) if _good(m.group(1))]
    if len(good) < 2:
        return h, txt(h)[:20000]
    groups, cur = [], [good[0]]
    for s, e in good[1:]:
        if s - cur[-1][1] < 4000:
            cur.append((s, e))
        else:
            groups.append(cur)
            cur = [(s, e)]
    groups.append(cur)
    best = max(groups, key=lambda g: sum(len(txt(h[s:e])) for s, e in g))
    body = h[best[0][0]:best[-1][1]]
    return body, txt(body)[:20000]


def cut_container(page, sel):
    """正文容器提示 #id / .class / tag → 该元素片段(同标签深度配平);取不到返回整页。"""
    sel = (sel or "").strip()
    if not sel:
        return page
    if sel.startswith("#"):
        attr = re.compile(r"""id\s*=\s*["']%s["']""" % re.escape(sel[1:]), re.I)
    elif sel.startswith("."):
        attr = re.compile(r"""class\s*=\s*["'][^"']*\b%s\b[^"']*["']""" % re.escape(sel[1:]), re.I)
    else:
        m = re.search(r"<%s\b.*?</%s\s*>" % (re.escape(sel), re.escape(sel)), page, re.I | re.S)
        return m.group(0) if m else page
    m = attr.search(page)
    if not m:
        return page
    st = page.rfind("<", 0, m.start())
    tm = re.match(r"<([a-zA-Z][\w-]*)", page[st:]) if st >= 0 else None
    if not tm:
        return page
    tag, depth = tm.group(1), 0
    for t in re.finditer(r"<(/?)%s\b[^>]*>" % re.escape(tag), page[st:], re.I):
        depth += -1 if t.group(1) else 1
        if depth == 0:
            return page[st:st + t.end()]
    return page[st:]


def ensure_html(content):
    """接口正文 → HTML:剥注释与噪音标签(script/audio/…);纯文本 → <p>(按空行分段)。"""
    content = COMMENT.sub(" ", content or "")
    if "<" in content:
        return NOISE.sub(" ", content)
    paras = [escape(x.strip()) for x in re.split(r"\n\s*\n|\r\n\r\n", content) if x.strip()]
    return "".join("<p>%s</p>" % p for p in paras) or "<p>%s</p>" % escape(content[:20000])


def paginate(body, target=None, max_pages=60):
    """按完整块切页(复合块 figure 等整体占位),标签天然平衡,<p> 不跨页(译文按段号对齐依赖此点)。"""
    target = target or core.setting("j_page_chars", 1400)
    units = []

    def keep(m):
        units.append(m.group(0))
        return "\x00U%d\x00" % (len(units) - 1)
    h = UNIT.sub(keep, body)
    cuts = sorted(set([0] + [m.start() for m in BLOCK.finditer(h)] + [len(h)]))
    pages, cur, n = [], "", 0
    for a, b in zip(cuts, cuts[1:]):
        frag = h[a:b]
        if not frag.strip():
            continue
        t = len(txt(frag))
        if cur and n + t > target:
            pages.append(cur)
            cur, n = "", 0
        cur += frag
        n += t
    if cur.strip():
        pages.append(cur)
    if len(pages) > max_pages:
        pages = pages[:max_pages - 1] + ["".join(pages[max_pages - 1:])]
    back = lambda s: re.sub(r"\x00U(\d+)\x00", lambda m: units[int(m.group(1))], s)
    return [back(p) for p in pages] or [body]


def src_of(tag):
    for _k, v in SRC.findall(tag):
        v = unescape(v.strip())
        if v and not v.startswith(("#", "javascript:", "data:")):
            return v
    return ""


def save_img(src, referer=None):
    """下载 + Pillow 校验转码(最长边 1600 / JPEG85;动图原样)。文件名 = sha1(url) 前 16 位。"""
    from PIL import Image
    try:
        r = core._sess.get(src, timeout=15, headers={"Referer": referer} if referer else {})
        if r.status_code != 200 or len(r.content) > (8 << 20):
            return False, "", 0, 0
        im = Image.open(io.BytesIO(r.content))
        im.load()
        name = hashlib.sha1(src.encode()).hexdigest()[:16]
        if getattr(im, "n_frames", 1) > 1:
            name += ".gif"
            with open(os.path.join(core.IMG_DIR, name), "wb") as f:
                f.write(r.content)
            return True, name, im.width, im.height
        im = im.convert("RGB")
        im.thumbnail((1600, 1600))
        name += ".jpg"
        im.save(os.path.join(core.IMG_DIR, name), "JPEG", quality=85, optimize=True)
        return True, name, im.width, im.height
    except Exception as e:
        core.log.warning("图片失败 %s: %s", src[:60], str(e)[:60])
        return False, "", 0, 0


def localize(body, base, dry=False, referer=None):
    """原位置替换 img src;跟踪像素/无地址图移除;dry=只统计不下载(测试用)。"""
    limit = core.setting("j_img_max", 30)
    meta = []

    def one(m):
        tag = m.group(0)
        d = dict(DIM.findall(tag))
        try:
            if int(d.get("width", "99")) <= 2 or int(d.get("height", "99")) <= 2:
                return ""
        except ValueError:
            pass
        src = src_of(tag)
        if not src:
            return ""
        full = urljoin(base, src)
        if len(meta) >= limit:
            meta.append({"src": full, "ok": False, "why": "limit"})
            return ""
        if dry:
            meta.append({"src": full, "ok": True, "local": ""})
            return tag
        ok, local, w, h = save_img(full, referer)
        meta.append({"src": full, "ok": ok, "local": local})
        if not ok:
            return "<span class='jmiss'>[图片未下载]</span>"
        return ("<img src='/journalist/img/%s' width='%d' height='%d' loading='lazy' "
                "style='max-width:100%%;height:auto'>" % (local, w, h))
    return IMG.sub(one, body), meta
